import { useCallback, useEffect, useRef, useState } from 'react'
import { NetworkError } from '../api.ts'
import { Label } from '../ui/Label.tsx'
import { VoxlClient } from '../../../server/slate/browser/static/voxl.js'
import { command } from '../../../server/slate/browser/static/voxl-protocol.js'
import {
  browserApi,
  clock,
  describeAction,
  describeError,
  socketUrl,
  type BrowserAction,
  type BrowserLiveState,
} from './live.tsx'

type Voxl = VoxlClient

type Control = 'watching' | 'asking' | 'holding'

const TAP_SLOP = 10
const EMPTY: BrowserLiveState = { version: null, online: false, active: false, held: false, page: null, actions: [], errors: [] }

function useLiveState(offline: boolean): [BrowserLiveState, string] {
  const [state, setState] = useState<BrowserLiveState>(EMPTY)
  const [problem, setProblem] = useState('')
  useEffect(() => {
    if (offline) return
    let live = true
    let version: number | null = null
    const loop = async () => {
      while (live) {
        try {
          const fresh = await browserApi.live(version, version === null ? 0 : 20)
          if (!live) return
          version = fresh.version
          setState(fresh)
          setProblem('')
        } catch (failure) {
          if (!live) return
          console.warn('slate.browser: live state failed', failure)
          setProblem(failure instanceof NetworkError ? 'Reconnecting to Slate.' : (failure as Error).message)
          await new Promise(done => setTimeout(done, 3000))
        }
      }
    }
    void loop()
    return () => { live = false }
  }, [offline])
  return [state, problem]
}

function useTouchControl(client: Voxl | null, holding: boolean) {
  useEffect(() => {
    if (!client || !holding) return
    const canvas = client.canvas
    let start: { x: number; y: number } | null = null
    let last: { x: number; y: number } | null = null
    let moved = false
    const point = (event: TouchEvent) => ({ x: event.touches[0]?.clientX ?? 0, y: event.touches[0]?.clientY ?? 0 })
    const scale = () => client.desk.w / (canvas.clientWidth || 1)
    const began = (event: TouchEvent) => {
      if (event.touches.length !== 1) return
      event.preventDefault()
      start = point(event)
      last = start
      moved = false
      client.send(command.move(...client.toDesk({ clientX: start.x, clientY: start.y })))
    }
    const moving = (event: TouchEvent) => {
      if (!start || !last || event.touches.length !== 1) return
      event.preventDefault()
      const now = point(event)
      if (Math.hypot(now.x - start.x, now.y - start.y) > TAP_SLOP) moved = true
      if (moved) {
        const k = scale()
        client.send(command.scroll((last.x - now.x) * k, (last.y - now.y) * k))
      }
      last = now
    }
    const ended = (event: TouchEvent) => {
      if (!start) return
      event.preventDefault()
      if (!moved) {
        client.send(command.move(...client.toDesk({ clientX: start.x, clientY: start.y })))
        client.send(command.button(1, true))
        client.send(command.button(1, false))
      }
      start = null
      last = null
    }
    canvas.addEventListener('touchstart', began, { passive: false })
    canvas.addEventListener('touchmove', moving, { passive: false })
    canvas.addEventListener('touchend', ended, { passive: false })
    canvas.addEventListener('touchcancel', ended, { passive: false })
    return () => {
      canvas.removeEventListener('touchstart', began)
      canvas.removeEventListener('touchmove', moving)
      canvas.removeEventListener('touchend', ended)
      canvas.removeEventListener('touchcancel', ended)
    }
  }, [client, holding])
}

function Still({ action, onClose }: { action: BrowserAction; onClose: () => void }) {
  const [size, setSize] = useState<{ shown: number; natural: number } | null>(null)
  const scale = size ? size.shown / size.natural : 0
  return (
    <div className="live-still" role="dialog" aria-label="What Slate saw">
      <div className="live-still-bar">
        <span className="mono">{clock(action.at)}</span>
        <span className="grow">{describeAction(action)}</span>
        <button type="button" className="pill" onClick={onClose}>Back to live</button>
      </div>
      <div className="live-still-frame">
        <img
          src={`/api/browser/stills/${action.id}`}
          alt={describeAction(action)}
          onLoad={event => setSize({ shown: event.currentTarget.clientWidth, natural: event.currentTarget.naturalWidth })}
        />
        {scale > 0 && action.box && (
          <span className="live-box" style={{ left: action.box.x * scale, top: action.box.y * scale, width: action.box.width * scale, height: action.box.height * scale }} />
        )}
        {scale > 0 && action.point && (
          <span className="live-point" style={{ left: action.point.x * scale, top: action.point.y * scale }} />
        )}
      </div>
    </div>
  )
}

export function BrowserLive({ offline }: { offline: boolean }) {
  const [state, problem] = useLiveState(offline)
  const stage = useRef<HTMLDivElement>(null)
  const holdSocket = useRef<WebSocket | null>(null)
  const [client, setClient] = useState<Voxl | null>(null)
  const clientRef = useRef<Voxl | null>(null)
  const [drawn, setDrawn] = useState(false)
  const [control, setControl] = useState<Control>('watching')
  const [shown, setShown] = useState<BrowserAction | null>(null)
  const [holdProblem, setHoldProblem] = useState('')

  useEffect(() => {
    if (offline || !stage.current) return
    let current: Voxl | null = null
    let timer: ReturnType<typeof setTimeout> | undefined
    let stopped = false
    const connect = () => {
      if (stopped || !stage.current) return
      const made = new VoxlClient(stage.current, socketUrl('/screen'))
      current = made
      made.viewOnly = holdSocket.current === null
      made.addEventListener('drawn', () => setDrawn(true))
      made.addEventListener('disconnect', () => {
        if (current !== made) return
        current = null
        clientRef.current = null
        setClient(null)
        setDrawn(false)
        if (!stopped) timer = setTimeout(connect, 1500)
      })
      clientRef.current = made
      setClient(made)
    }
    connect()
    return () => {
      stopped = true
      clearTimeout(timer)
      const ending = current
      current = null
      ending?.end()
    }
  }, [offline])

  const handBack = useCallback(() => {
    const socket = holdSocket.current
    holdSocket.current = null
    setControl('watching')
    socket?.close()
  }, [])

  const takeOver = useCallback(() => {
    if (holdSocket.current) return
    setHoldProblem('')
    const socket = new WebSocket(socketUrl('/hold?mode=auto'))
    holdSocket.current = socket
    setControl('asking')
    socket.onmessage = ({ data }) => {
      if (data !== 'held' || holdSocket.current !== socket) return
      setControl('holding')
    }
    socket.onclose = event => {
      if (holdSocket.current !== socket) return
      holdSocket.current = null
      setControl('watching')
      if (event.code !== 1000 && event.code !== 1005) {
        console.warn('slate.browser: the hold ended', event.code, event.reason)
        setHoldProblem(event.code === 4401 ? 'Sign in again to take over.' : 'Slate took the browser back because the connection dropped.')
      }
    }
  }, [])

  useEffect(() => {
    const away = () => { if (document.hidden && holdSocket.current) handBack() }
    document.addEventListener('visibilitychange', away)
    window.addEventListener('pagehide', handBack)
    return () => {
      document.removeEventListener('visibilitychange', away)
      window.removeEventListener('pagehide', handBack)
      handBack()
    }
  }, [handBack])

  const holding = control === 'holding'

  useEffect(() => {
    const current = clientRef.current
    if (!current) return
    current.viewOnly = !holding
    if (holding) current.focus()
    else current.blur()
  }, [client, holding])

  useTouchControl(client, holding)

  const heldElsewhere = state.held && control === 'watching'
  const status = !state.online
    ? { tone: 'off' as const, text: 'Browser offline' }
    : holding
      ? { tone: 'bad' as const, text: 'You have the browser' }
      : heldElsewhere
        ? { tone: 'bad' as const, text: 'Taken over on another screen' }
        : state.active
          ? { tone: 'working' as const, text: 'Slate is browsing' }
          : { tone: 'good' as const, text: 'Browser idle' }

  return (
    <div className={`live ${holding ? 'holding' : ''}`}>
      <Label tone={status.tone}>{status.text}</Label>
      <h1 className="live-title">{state.page?.title || (state.online ? 'No open page' : 'Waiting for the browser')}</h1>
      {state.page?.url && <p className="quiet live-url">{state.page.url}</p>}
      <div className="live-grid">
        <div className="live-stage-wrap">
          <div className={`live-stage ${holding ? 'held' : ''}`} ref={stage}>
            {!drawn && (
              <div className="live-empty">
                <span className="mono">{state.online ? 'Connecting to the live picture' : 'Waiting for the agent browser'}</span>
              </div>
            )}
          </div>
          {shown && <Still action={shown} onClose={() => setShown(null)} />}
          <div className="live-controls">
            {holding ? (
              <>
                <button type="button" className="pill solid" onClick={handBack}>Hand back to Slate</button>
                <button type="button" className="pill live-keyboard" onClick={() => clientRef.current?.focus()}>Keyboard</button>
                <span className="mono live-hint">Slate waits while you have it</span>
              </>
            ) : (
              <>
                <button
                  type="button"
                  className="pill solid"
                  disabled={offline || !drawn || control === 'asking' || heldElsewhere}
                  onClick={takeOver}
                >
                  {control === 'asking' ? 'Taking over' : 'Take over'}
                </button>
                <span className="mono live-hint">{heldElsewhere ? 'Someone has it on another screen' : 'Watching live'}</span>
              </>
            )}
          </div>
          {(holdProblem || problem) && <p className="error" role="alert">{holdProblem || problem}</p>}
        </div>
        <section className="live-feed" aria-label="What Slate did">
          <h2>Actions</h2>
          {state.actions.length === 0 ? (
            <p className="quiet">Slate’s clicks, typing and pages show here as it browses.</p>
          ) : (
            <ol>
              {[...state.actions].reverse().map(action => {
                const errors = state.errors.filter(error => error.after === action.id)
                const mine = action.kind === 'take over' || action.kind === 'hand back'
                return (
                  <li key={action.id} className={`${mine ? 'yours' : ''} ${shown?.id === action.id ? 'shown' : ''}`}>
                    <button type="button" disabled={!action.still} onClick={() => setShown(action)}>
                      <span className="mono">{clock(action.at)}</span>
                      <span className="grow">{describeAction(action)}</span>
                      {action.still && <span className="meta">View</span>}
                    </button>
                    {errors.map((error, at) => <p key={at} className="live-error">{describeError(error)}</p>)}
                  </li>
                )
              })}
            </ol>
          )}
        </section>
      </div>
    </div>
  )
}
