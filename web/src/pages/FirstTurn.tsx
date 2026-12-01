import { useEffect, useRef, useState } from 'react'
import { api, type Device, type Turn } from '../api.ts'
import { demoSlate } from '../setup/demo.ts'
import { VoiceConnection, type VoiceState } from '../voice.ts'

function DemoMicrophone() {
  const connection = useRef<VoiceConnection | null>(null)
  const [state, setState] = useState<VoiceState>('offline')
  const [error, setError] = useState('')
  useEffect(() => () => { void connection.current?.disconnect() }, [])

  const start = () => {
    setError('')
    const client = new VoiceConnection(setState, () => {}, () => {}, () => {}, setError, () => {}, () => {}, { url: demoSlate.socketUrl(), token: demoSlate.token })
    connection.current = client
    void client.connect()
  }

  if (state === 'offline') {
    return (
      <div className="actions">
        <button className="quiet" onClick={start}>Use this computer’s microphone as the demo Slate</button>
        {error && <p className="error" role="alert">{error}</p>}
      </div>
    )
  }
  const recording = state === 'recording'
  return (
    <div className="actions">
      <button
        className={`primary talk ${recording ? 'active' : ''}`}
        disabled={state === 'connecting'}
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

export function FirstTurn({ device, onDone }: { device: Device; onDone: () => void }) {
  const [baseline, setBaseline] = useState<string | null | undefined>(undefined)
  const [turn, setTurn] = useState<Turn>()
  const demo = device.hardware_id === demoSlate.hardwareId

  useEffect(() => {
    let live = true
    let timer: ReturnType<typeof setTimeout>
    const poll = async () => {
      try {
        const found = await api.turn(device.id)
        if (!live) return
        setBaseline(current => current === undefined ? found.turn_id ?? null : current)
        setTurn(found)
      } catch (failure) {
        console.warn('slate.setup: turn check failed', failure)
      }
      if (live) timer = setTimeout(poll, 1200)
    }
    void poll()
    return () => { live = false; clearTimeout(timer) }
  }, [device.id])

  const heard = turn?.turn_id && baseline !== undefined && turn.turn_id !== baseline ? turn : undefined
  return (
    <>
      <h1>Say hello to {device.name}</h1>
      {!heard && (
        <>
          <p>Hold the button on Slate, ask “What can you do?”, then let go. Slate answers out loud and this page shows what it heard.</p>
          {demo && <DemoMicrophone />}
          {turn && !turn.online && <p className="error">Slate just went offline. Check its screen.</p>}
        </>
      )}
      {heard && (
        <>
          <dl className="said">
            <dt>Slate heard</dt>
            <dd>{heard.transcript || 'Nothing it could make out'}</dd>
            <dt>Slate said</dt>
            <dd>{(heard.reply ?? '').length > 240 ? `${heard.reply!.slice(0, 240).trimEnd()}…` : heard.reply}</dd>
          </dl>
          <p>{heard.transcript ? 'The microphone, speaker and your account all work.' : 'Slate is listening but heard nothing clear. Try again a little closer.'}</p>
        </>
      )}
      <div className="actions">
        {heard?.transcript ? <button className="primary" onClick={onDone}>Finish</button> : <button className="link" onClick={onDone}>Skip for now</button>}
      </div>
    </>
  )
}
