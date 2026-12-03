import { lazy, Suspense, useEffect, useState } from 'react'
import { listDevices, NetworkError, type Device } from '../api.ts'
import { events } from '../events.ts'
import { readCachedDevices, writeCachedDevices, type PwaState } from '../pwa.ts'
import { Label } from '../ui/Label.tsx'
import { useOfflineHint } from '../ui/hint.ts'
import { InstallPrompt } from '../ui/PwaBar.tsx'
import { present, seen } from '../seen.ts'

const Approvals = lazy(() => import('../approvals/Approvals.tsx').then(m => ({ default: m.Approvals })))
const RecentTasks = lazy(() => import('../tasks/RecentTasks.tsx').then(m => ({ default: m.RecentTasks })))
const WatchLive = lazy(() => import('../browser/live.tsx').then(m => ({ default: m.WatchLive })))

export function Home({ offline, pwaState, initialDevices, bootReady = true }: { offline: boolean; pwaState: PwaState; initialDevices?: Device[]; bootReady?: boolean }) {
  const [liveDevices, setLiveDevices] = useState<Device[] | undefined>(undefined)
  const [cached] = useState(() => readCachedDevices()?.devices)
  const [error, setError] = useState('')
  const devices = liveDevices ?? initialDevices ?? cached

  useEffect(() => {
    if (!bootReady) return
    let live = true
    const load = () => listDevices()
      .then(found => {
        if (!live) return
        writeCachedDevices(found)
        setLiveDevices(found)
        setError('')
      })
      .catch(failure => {
        if (!live) return
        if (failure instanceof NetworkError) return
        setError(String(failure.message ?? failure))
      })
    load()
    const unsubscribe = events.subscribe(event => {
      if (event.type === 'device') {
        setLiveDevices(current => {
          const base = current ?? initialDevices ?? cached
          if (!base) return current
          const next = base.map(device => present(device, event))
          writeCachedDevices(next)
          return next
        })
      } else if (event.type === 'devices' || event.type === 'reconnect') {
        load()
      }
    })
    const timer = setInterval(() => {
      if (!events.connected && document.visibilityState === 'visible') load()
    }, 30_000)
    return () => { live = false; unsubscribe(); clearInterval(timer) }
  }, [offline, initialDevices, bootReady, cached])

  useOfflineHint(!offline ? '' : !devices
    ? 'Your Slates show here once you reconnect.'
    : devices.length === 0
      ? 'Setting up a Slate needs the internet.'
      : 'Showing your Slates as last seen. Live status and changes return once you reconnect.')

  if (!devices) {
    if (error) return <p className="error" role="alert">{error}</p>
    if (offline) {
      return (
        <>
          <Label tone="off">Not loaded yet</Label>
          <h1>Your Slates</h1>
          <InstallPrompt state={pwaState} />
        </>
      )
    }
    return null
  }

  const onlineCount = offline ? 0 : devices.filter(device => device.online).length
  if (devices.length === 0) {
    return (
      <>
        <Label tone={offline ? 'off' : 'idle'}>New Slate</Label>
        <h1>Set up your Slate</h1>
        <p className="quiet">Turn Slate on and keep it nearby. It takes about two minutes.</p>
        <div className="actions"><button type="button" className="pill solid" disabled={offline} onClick={() => { location.hash = '#/setup' }}>Set up a Slate</button></div>
        <InstallPrompt state={pwaState} />
      </>
    )
  }
  return (
    <>
      <Suspense fallback={null}><Approvals offline={offline} /></Suspense>
      <Label tone={onlineCount > 0 ? 'good' : 'off'}>
        {devices.length} {devices.length === 1 ? 'Slate' : 'Slates'}{' '}
        <span className="dim">{offline ? 'as last seen' : `${onlineCount} online`}</span>
      </Label>
      <h1>Your Slates</h1>
      <Suspense fallback={null}><WatchLive offline={offline} /></Suspense>
      <ul className="tiles">
        {devices.map(device => (
          <li key={device.id}>
            <a className="tile" href={`#/device/${device.id}`}>
              <span aria-hidden="true" className={`dot ${!offline && device.online ? 'good' : 'off'}`} />
              <span className="grow">{device.name}</span>
              <span className="meta">{offline ? 'Status unknown' : seen(device)}</span>
            </a>
          </li>
        ))}
      </ul>
      <div className="actions"><button type="button" className="pill" disabled={offline} onClick={() => { location.hash = '#/setup' }}>Set up another Slate</button></div>
      <Suspense fallback={null}><RecentTasks offline={offline} /></Suspense>
      {error && <p className="error" role="alert">{error}</p>}
      <InstallPrompt state={pwaState} />
    </>
  )
}
