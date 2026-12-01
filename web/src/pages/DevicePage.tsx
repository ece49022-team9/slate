import { lazy, Suspense, useEffect, useState } from 'react'
import { api, NetworkError, type Device, type Turn } from '../api.ts'
import { localTime } from '../setup/home.ts'
import { homeApi } from '../setup/homeApi.ts'
import { events } from '../events.ts'
import { readCachedDevices } from '../pwa.ts'
import { useOfflineHint } from '../ui/hint.ts'
import { Label } from '../ui/Label.tsx'
import { seen } from '../seen.ts'

const TurnCard = lazy(() => import('../ui/TurnCard.tsx').then(m => ({ default: m.TurnCard })))
const HomeStep = lazy(() => import('../setup/HomeStep.tsx').then(m => ({ default: m.HomeStep })))

export function DevicePage({ id, offline }: { id: string; offline: boolean }) {
  const [device, setDevice] = useState<Device | undefined>(() => readCachedDevices()?.devices.find(item => item.id === id))
  const [error, setError] = useState('')
  const [name, setName] = useState('')
  const [renaming, setRenaming] = useState(false)
  const [confirming, setConfirming] = useState(false)
  const [turn, setTurn] = useState<Turn>()
  const [moving, setMoving] = useState(false)

  useEffect(() => {
    let live = true
    const load = () => api.device(id)
      .then(found => {
        if (!live) return
        setDevice(found)
        setError('')
      })
      .catch(failure => {
        if (!live) return
        if (failure instanceof NetworkError) return
        setError(String(failure.message))
      })
    const loadTurn = () => api.turn(id)
      .then(found => { if (live) setTurn(found) })
      .catch(failure => console.warn('slate.device: latest turn unavailable', failure))
    load()
    if (!offline) loadTurn()
    const unsubscribe = events.subscribe(event => {
      if (event.type === 'turn' && event.device_id === id) {
        setTurn({ online: true, turn_id: event.turn_id, transcript: event.transcript, reply: event.reply, card: event.card })
      } else if (event.type === 'device' && event.device_id === id) {
        setDevice(current => current
          ? { ...current, online: event.online, last_seen_at: event.online ? Date.now() / 1000 : current.last_seen_at }
          : current)
      } else if (event.type === 'devices' || event.type === 'reconnect') {
        load()
        if (event.type === 'reconnect') loadTurn()
      }
    })
    const timer = setInterval(() => {
      if (events.connected || document.visibilityState !== 'visible') return
      load()
      loadTurn()
    }, 30_000)
    return () => { live = false; unsubscribe(); clearInterval(timer) }
  }, [id, offline])

  useEffect(() => {
    if (device?.name) document.title = device.name
  }, [device?.name])

  useOfflineHint(!offline ? '' : device
    ? `Showing ${device.name} as last seen. You can still change its Wi-Fi over Bluetooth, USB or Slate Wi-Fi.`
    : 'This Slate shows here once you reconnect.')

  if (!device) {
    if (error) return <><h1>This Slate isn’t on your account</h1><p className="error" role="alert">{error}</p></>
    if (offline) return <><Label tone="off">Not loaded yet</Label><h1>Your Slate</h1></>
    return null
  }

  const rename = async () => {
    try {
      setDevice({ ...await api.rename(device.id, name.trim()), online: device.online })
      setRenaming(false)
      setError('')
    } catch (failure) {
      setError(failure instanceof NetworkError ? 'The name didn’t save because the connection dropped.' : (failure as Error).message)
    }
  }

  const forget = async () => {
    try {
      await api.forget(device.id)
      location.hash = '#/'
    } catch (failure) {
      setError(failure instanceof NetworkError ? `${device.name} is still on your account because the connection dropped.` : (failure as Error).message)
    }
  }

  const liveOnline = !offline && device.online

  if (moving) {
    return (
      <Suspense fallback={null}>
        <HomeStep
          title={`Where does ${device.name} live?`}
          intro="Slate uses its home for the weather, the time and places nearby, and its clock follows it."
          current={device.home}
          offline={offline}
          saveLabel="Save home"
          onSave={async place => {
            setDevice(await homeApi.setHome(device.id, place))
            setMoving(false)
          }}
          onCancel={() => setMoving(false)}
        />
      </Suspense>
    )
  }

  return (
    <>
      <Label tone={liveOnline ? 'good' : 'off'}>{offline ? 'Status unknown' : seen(device)}</Label>
      {renaming ? (
        <form onSubmit={event => { event.preventDefault(); void rename() }}>
          <label htmlFor="name">Name</label>
          <input id="name" value={name} maxLength={32} autoFocus onChange={event => setName(event.target.value)} />
          <div className="actions">
            <button type="submit" className="pill solid" disabled={offline || !name.trim()}>Save name</button>
            <button type="button" className="pill" onClick={() => setRenaming(false)}>Cancel</button>
          </div>
        </form>
      ) : (
        <h1>{device.name}</h1>
      )}

      <ul className="tiles">
        <li><button type="button" className="tile" disabled={offline} onClick={() => setMoving(true)}><span className="grow">{device.home ? `Home: ${device.home.city}` : 'Set where Slate lives'}</span><span className="meta">{offline ? 'Needs a connection' : device.home ? localTime(device.home.time_zone) : 'For weather and time'}</span></button></li>
        <li><button type="button" className="tile" onClick={() => { location.hash = `#/device/${device.id}/wifi` }}><span className="grow">Change or add Wi-Fi</span><span className="meta">Up to four networks</span></button></li>
        {!renaming && <li><button type="button" className="tile" disabled={offline} onClick={() => { setName(device.name); setRenaming(true) }}><span className="grow">Rename</span>{offline && <span className="meta">Needs a connection</span>}</button></li>}
        {!confirming && <li><button type="button" className="tile danger" disabled={offline} onClick={() => setConfirming(true)}><span className="grow">Remove from your account</span>{offline && <span className="meta">Needs a connection</span>}</button></li>}
      </ul>
      {turn?.card && (
        <>
          <h2>Last answer</h2>
          {turn.transcript && <p className="quiet">{turn.transcript}</p>}
          <Suspense fallback={null}><TurnCard card={turn.card} screen={`/api/devices/${device.id}/turn/screen.png?turn=${encodeURIComponent(turn.turn_id ?? '')}`} /></Suspense>
        </>
      )}
      {confirming && (
        <>
          <p className="quiet" style={{ marginTop: '2rem' }}>{device.name} stops working with your account at once. If it’s online, it forgets its key and waits to be set up again. Its Wi-Fi stays saved.</p>
          <div className="actions">
            <button type="button" className="pill solid danger-solid" disabled={offline} onClick={() => void forget()}>Remove {device.name}</button>
            <button type="button" className="pill" onClick={() => setConfirming(false)}>Keep it</button>
          </div>
        </>
      )}
      {error && <p className="error" role="alert">{error}</p>}
    </>
  )
}
