import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import { type Device, type Turn } from '../api.ts'
import { api } from '../deviceApi.ts'
import { events } from '../events.ts'
import type { VoiceConnection, VoiceState } from '../voice.ts'

const TurnCard = lazy(() => import('../ui/TurnCard.tsx').then(m => ({ default: m.TurnCard })))
const loadVoice = () => import('../voice.ts')
const loadDemo = () => import('../setup/demo.ts')

function isDemoHardware(hardwareId: string): boolean {
  try {
    return sessionStorage.getItem('slate.demo.hardware') === hardwareId
  } catch {
    return false
  }
}

function DemoMicrophone() {
  const connection = useRef<VoiceConnection | null>(null)
  const [state, setState] = useState<VoiceState>('offline')
  const [error, setError] = useState('')
  useEffect(() => () => { void connection.current?.disconnect() }, [])

  const start = async () => {
    setError('')
    const [{ VoiceConnection: Client }, { demoSlate }] = await Promise.all([loadVoice(), loadDemo()])
    const client = new Client(setState, () => {}, () => {}, () => {}, setError, () => {}, () => {}, { url: demoSlate.socketUrl(), token: demoSlate.token })
    connection.current = client
    void client.connect()
  }

  if (state === 'offline') {
    return (
      <div className="actions">
        <button type="button" className="pill" onClick={() => void start()}>Use this device’s microphone</button>
        {error && <p className="error" role="alert">{error}</p>}
      </div>
    )
  }
  const recording = state === 'recording'
  return (
    <div className="actions">
      <button
        type="button"
        className={`pill solid talk ${recording ? 'active' : ''}`}
        disabled={state === 'connecting'}
        onContextMenu={event => event.preventDefault()}
        onPointerDown={event => { event.currentTarget.setPointerCapture(event.pointerId); void connection.current?.start() }}
        onPointerUp={() => void connection.current?.finish()}
        onPointerCancel={() => void connection.current?.cancel()}
      >
        {recording ? 'Listening…' : state === 'connecting' ? 'Connecting…' : 'Hold to talk'}
      </button>
      {error && <p className="error" role="alert">{error}</p>}
    </div>
  )
}

export function FirstTurn({ device, offline = false, onDone }: { device: Device; offline?: boolean; onDone: () => void }) {
  const [baseline, setBaseline] = useState<string | null | undefined>(undefined)
  const [turn, setTurn] = useState<Turn>()
  const demo = isDemoHardware(device.hardware_id)

  useEffect(() => {
    let live = true
    let timer: ReturnType<typeof setTimeout>
    const poll = async () => {
      if (navigator.onLine === false) {
        if (live) timer = setTimeout(poll, 5_000)
        return
      }
      try {
        const found = await api.turn(device.id)
        if (!live) return
        setBaseline(current => current === undefined ? found.turn_id ?? null : current)
        setTurn(found)
      } catch (failure) {
        console.warn('slate.setup: turn check failed', failure)
      }
      if (live) timer = setTimeout(poll, events.connected ? 15_000 : 1200)
    }
    const unsubscribe = events.subscribe(event => {
      if (event.type === 'turn' && event.device_id === device.id) {
        setBaseline(current => current === undefined ? null : current)
        setTurn({ online: true, turn_id: event.turn_id, transcript: event.transcript, reply: event.reply, card: event.card })
      } else if (event.type === 'device' && event.device_id === device.id) {
        setTurn(current => current ? { ...current, online: event.online } : { online: event.online })
      } else if (event.type === 'reconnect') {
        clearTimeout(timer)
        void poll()
      }
    })
    void poll()
    return () => { live = false; unsubscribe(); clearTimeout(timer) }
  }, [device.id])

  const heard = turn?.turn_id && baseline !== undefined && turn.turn_id !== baseline ? turn : undefined
  return (
    <>
      <h1>Say hello to {device.name}</h1>
      {!heard && (
        <>
          <p className="quiet">Hold the button on Slate, ask “What can you do?”, then let go.</p>
          {demo && <DemoMicrophone />}
          {!offline && turn && !turn.online && <p className="error" role="alert">Slate just went offline. Check its screen.</p>}
        </>
      )}
      {heard && (
        <>
          <dl className="said">
            <div><dt className="mono">Slate heard</dt>
            <dd>{heard.transcript || 'Nothing it could make out'}</dd></div>
            <div><dt className="mono">Slate said</dt>
            <dd>{(heard.reply ?? '').length > 240 ? `${heard.reply!.slice(0, 240).trimEnd()}…` : heard.reply}</dd></div>
          </dl>
          {heard.card && <Suspense fallback={null}><TurnCard card={heard.card} screen={`/api/devices/${device.id}/turn/screen.png?turn=${encodeURIComponent(heard.turn_id ?? '')}`} /></Suspense>}
          {!heard.transcript && <p className="quiet" style={{ marginTop: '1.5rem' }}>Slate heard nothing clear. Try again a little closer.</p>}
        </>
      )}
      <div className="actions">
        {heard?.transcript ? <button type="button" className="pill solid" onClick={onDone}>Finish</button> : <button type="button" className="text" onClick={onDone}>Skip for now</button>}
      </div>
    </>
  )
}
