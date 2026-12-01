import { useEffect, useRef, useState } from 'react'
import { VoiceConnection, type Approval, type Call, type VoiceState } from '../voice.ts'

const labels: Record<VoiceState, string> = {
  offline: 'Microphone disconnected',
  connecting: 'Connecting your microphone…',
  ready: 'Ready',
  starting: 'Opening microphone…',
  recording: 'Listening',
  transcribing: 'Finishing the transcript…',
  responding: 'Working on your request…',
}

export function Talk() {
  const connection = useRef<VoiceConnection | null>(null)
  const [state, setState] = useState<VoiceState>('offline')
  const [transcript, setTranscript] = useState('')
  const [final, setFinal] = useState(false)
  const [reply, setReply] = useState('')
  const [audioBlocked, setAudioBlocked] = useState(false)
  const [error, setError] = useState('')
  const [tool, setTool] = useState('')
  const [approval, setApproval] = useState<Approval>()
  const [call, setCall] = useState<Call>({ state: 'idle', heard: '', said: '' })

  useEffect(() => {
    const cancel = () => {
      if (document.hidden) void connection.current?.cancel()
    }
    const disconnect = () => void connection.current?.disconnect()
    document.addEventListener('visibilitychange', cancel)
    window.addEventListener('pagehide', disconnect)
    return () => {
      document.removeEventListener('visibilitychange', cancel)
      window.removeEventListener('pagehide', disconnect)
      disconnect()
    }
  }, [])

  function connect(): void {
    setError('')
    const client = new VoiceConnection(setState, (text, done) => {
      setTranscript(text)
      setFinal(done)
    }, setReply, setAudioBlocked, setError, (name, request) => {
      setTool(name)
      setApproval(request)
    }, setCall)
    connection.current = client
    void client.connect()
  }

  const canTalk = state === 'ready' || state === 'starting' || state === 'recording' || state === 'transcribing' || state === 'responding'
  const busy = state === 'starting' || state === 'recording' || state === 'transcribing' || state === 'responding'
  const calling = call.state !== 'idle'

  return (
    <>
      <h1>Talk from this computer</h1>
      <p>This page acts as a Slate, using this computer’s microphone and speakers. Hold Talk to speak and let go to finish.</p>
      <section aria-label="Microphone">
        <p className="state" role="status">{labels[state]}</p>
        <div className="controls">
          {state === 'offline' ? (
            <button className="primary" onClick={connect}>Connect microphone</button>
          ) : (
            <button className="quiet" disabled={state === 'connecting'} onClick={() => void connection.current?.disconnect()}>
              Disconnect
            </button>
          )}
          <button
            className={`primary talk ${state === 'recording' ? 'active' : ''}`}
            disabled={!canTalk || calling}
            aria-label="Hold to talk"
            aria-pressed={state === 'recording'}
            onPointerDown={(event) => {
              if (event.button !== 0) return
              event.preventDefault()
              event.currentTarget.setPointerCapture(event.pointerId)
              void connection.current?.start()
            }}
            onPointerUp={() => void connection.current?.finish()}
            onPointerCancel={() => void connection.current?.cancel()}
            onKeyDown={(event) => {
              if ((event.key === ' ' || event.key === 'Enter') && !event.repeat) {
                event.preventDefault()
                void connection.current?.start()
              }
            }}
            onKeyUp={(event) => {
              if (event.key === ' ' || event.key === 'Enter') {
                event.preventDefault()
                void connection.current?.finish()
              }
            }}
            onBlur={() => { if (state === 'recording' || state === 'starting') void connection.current?.cancel() }}
          >
            {state === 'recording' ? 'Listening…' : 'Talk'}
          </button>
          {busy && <button className="quiet" onClick={() => void connection.current?.cancel()}>Cancel</button>}
          {canTalk && !busy && (
            <button className="quiet" onClick={() => void (calling ? connection.current?.hangUp() : connection.current?.startCall())}>
              {call.state === 'live' ? 'End call' : call.state === 'connecting' ? 'Connecting…' : 'Call'}
            </button>
          )}
          {audioBlocked && <button className="quiet" onClick={() => void connection.current?.enableAudio()}>Enable reply audio</button>}
        </div>
        <p className="hint">Audio is sent only while you hold Talk or during a call. Hold Talk during a reply to interrupt it; on a call, just talk.</p>
        {error && <p role="alert" className="error">{error}</p>}
        {tool && <p role="status">Using {tool}…</p>}
        {approval && (
          <section aria-label="Tool approval">
            <p>Allow this tool request?</p>
            <pre>{approval.command}</pre>
            <button className="primary" onClick={() => void connection.current?.approve(approval, 'once')}>Allow once</button>
            <button className="quiet" onClick={() => void connection.current?.approve(approval, 'deny')}>Deny</button>
          </section>
        )}
      </section>
      {calling && (
        <section aria-label="Call" className="transcript">
          <h2>Call</h2>
          <p aria-live="polite">{call.said.trim() || (call.state === 'live' ? 'Slate is listening.' : 'Connecting the call…')}</p>
          <p>{call.heard.trim()}</p>
        </section>
      )}
      <section aria-label="Reply" className="transcript">
        <h2>Slate</h2>
        <p aria-live="polite">{reply || 'Slate’s reply will appear here.'}</p>
      </section>
      <section aria-label="Transcript" className="transcript">
        <h2>Transcript</h2>
        <p aria-live="polite" aria-atomic="true">
          {transcript || (final ? 'No speech detected. Try again.' : 'Your words will appear here.')}
        </p>
      </section>
    </>
  )
}
