import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  applyScreenFrame,
  applySerialLine,
  categorizeLine,
  initialBoardSnapshot,
  type BoardSnapshot,
  type LogCategory,
  type LogEntry,
} from '../bench/boardState.ts'
import {
  CHECKS,
  runCheck,
  type CheckId,
  type CheckPromptAction,
  type CheckResult,
} from '../bench/checks.ts'
import { rgb565ToRgba, type ScreenFrame } from '../bench/screenFrame.ts'
import { SerialLink } from '../bench/serialLink.ts'
import {
  WebSerialTransport,
  WebSocketSerialTransport,
  classifySerialError,
  pickWebSerialPort,
  webSerialSupported,
  type SerialByteTransport,
  type TransportStatus,
} from '../bench/transport.ts'
import { Label, type Tone } from '../ui/Label.tsx'
import benchCss from '../bench/bench.css?inline'

const MAX_LOG_LINES = 2000
const SCREEN_POLL_MS = 600
const SCREEN_WAIT_MS = 2200
const SCREEN_MISS_BACKOFF_MS = 6000
const DEFAULT_BRIDGE = 'ws://127.0.0.1:9225'

type LogFilter = 'all' | LogCategory

function initialResults(): Record<CheckId, CheckResult> {
  const map = {} as Record<CheckId, CheckResult>
  for (const item of CHECKS) {
    map[item.id] = {
      id: item.id,
      status: 'idle',
      summary: '',
      step: '',
      evidence: [],
      snapshots: [],
      startedAt: null,
      finishedAt: null,
    }
  }
  return map
}

function formatTime(epochMs: number): string {
  const d = new Date(epochMs)
  return (
    String(d.getHours()).padStart(2, '0') +
    ':' +
    String(d.getMinutes()).padStart(2, '0') +
    ':' +
    String(d.getSeconds()).padStart(2, '0') +
    '.' +
    String(d.getMilliseconds()).padStart(3, '0')
  )
}

function renderFrameToDataUrl(frame: ScreenFrame): string | undefined {
  if (typeof document === 'undefined') return undefined
  const canvas = document.createElement('canvas')
  canvas.width = frame.width
  canvas.height = frame.height
  const ctx = canvas.getContext('2d')
  if (!ctx) return undefined
  const rgba = rgb565ToRgba(frame.pixels)
  ctx.putImageData(new ImageData(new Uint8ClampedArray(rgba), frame.width, frame.height), 0, 0)
  return canvas.toDataURL('image/png')
}

function readBridgeParam(): string | null {
  const fromSearch = new URLSearchParams(location.search).get('bridge')
  if (fromSearch) return fromSearch
  const hashQuery = location.hash.split('?')[1]
  if (hashQuery) return new URLSearchParams(hashQuery).get('bridge')
  return null
}

function statusTone(status: TransportStatus): Tone {
  if (status === 'connected') return 'good'
  if (status === 'connecting' || status === 'reconnecting') return 'working'
  if (status === 'error') return 'bad'
  return 'off'
}

if (!document.getElementById('slate-bench-css')) {
  const style = document.createElement('style')
  style.id = 'slate-bench-css'
  style.textContent = benchCss
  document.head.append(style)
}

export function Bench() {
  const [transportStatus, setTransportStatus] = useState<TransportStatus>('idle')
  const [statusDetail, setStatusDetail] = useState('Plug in a Slate board over USB-C and click Connect.')
  const [portLabel, setPortLabel] = useState('')
  const [board, setBoard] = useState<BoardSnapshot>(() => initialBoardSnapshot())
  const [logs, setLogs] = useState<LogEntry[]>([])
  const [logFilter, setLogFilter] = useState<LogFilter>('all')
  const [logSearch, setLogSearch] = useState('')
  const [mirrorPaused, setMirrorPaused] = useState(false)
  const [hasFrame, setHasFrame] = useState(false)
  const [results, setResults] = useState<Record<CheckId, CheckResult>>(() => initialResults())
  const [runningCheck, setRunningCheck] = useState<CheckId | null>(null)
  const [showCloudSettings, setShowCloudSettings] = useState(false)
  const [cloudUrl, setCloudUrl] = useState(() => sessionStorage.getItem('slate.bench.cloudUrl') ?? '')
  const [cloudToken, setCloudToken] = useState(() => sessionStorage.getItem('slate.bench.cloudToken') ?? '')
  const [bridgeUrl, setBridgeUrl] = useState(() => readBridgeParam() ?? DEFAULT_BRIDGE)
  const [includeSpeakerTone, setIncludeSpeakerTone] = useState(false)
  const [rawCommand, setRawCommand] = useState('')
  const [copiedLog, setCopiedLog] = useState(false)

  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const logBoxRef = useRef<HTMLDivElement | null>(null)
  const transportRef = useRef<SerialByteTransport | null>(null)
  const linkRef = useRef<SerialLink | null>(null)
  const nextLogId = useRef(1)
  const audioTotalsRef = useRef({ frames: 0, bytes: 0 })
  const checkAbortRef = useRef<AbortController | null>(null)
  const pendingPromptRef = useRef<{ resolve: (actionId: string) => void; timer: ReturnType<typeof setTimeout> | null } | null>(null)
  const screenRequestAtRef = useRef<number | null>(null)
  const mirrorPausedRef = useRef(false)
  const runningCheckRef = useRef<CheckId | null>(null)
  const transportStatusRef = useRef<TransportStatus>('idle')
  const autoBridgeAttemptedRef = useRef(false)

  const supported = useMemo(() => webSerialSupported(), [])

  useEffect(() => {
    mirrorPausedRef.current = mirrorPaused
  }, [mirrorPaused])

  useEffect(() => {
    runningCheckRef.current = runningCheck
  }, [runningCheck])

  useEffect(() => {
    transportStatusRef.current = transportStatus
  }, [transportStatus])

  const appendLog = useCallback((line: string) => {
    const entry: LogEntry = {
      id: nextLogId.current++,
      at: Date.now(),
      line,
      category: categorizeLine(line),
    }
    setLogs(prev => {
      const next = prev.length >= MAX_LOG_LINES ? prev.slice(prev.length - MAX_LOG_LINES + 1) : prev
      return [...next, entry]
    })
  }, [])

  const paintFrame = useCallback((frame: ScreenFrame) => {
    const canvas = canvasRef.current
    if (!canvas) return
    if (canvas.width !== frame.width) canvas.width = frame.width
    if (canvas.height !== frame.height) canvas.height = frame.height
    const ctx = canvas.getContext('2d')
    if (!ctx) return
    const rgba = rgb565ToRgba(frame.pixels)
    ctx.putImageData(new ImageData(new Uint8ClampedArray(rgba), frame.width, frame.height), 0, 0)
    setHasFrame(true)
  }, [])

  const attachTransport = useCallback(
    async (factory: (onData: (chunk: Uint8Array) => void, onStatus: (status: TransportStatus, detail: string) => void) => SerialByteTransport) => {
      checkAbortRef.current?.abort()
      if (transportRef.current) {
        await transportRef.current.close().catch(() => {})
        transportRef.current = null
      }
      linkRef.current?.abortWaiters('Reconnecting')
      audioTotalsRef.current = { frames: 0, bytes: 0 }

      let transport: SerialByteTransport | null = null
      const link = new SerialLink(
        async data => {
          if (!transport) throw new Error('Not connected')
          if (data.length === 1 && data[0] === 0x76) {
            screenRequestAtRef.current = performance.now()
          }
          await transport.send(data)
        },
        {
          onLine(line) {
            appendLog(line)
            setBoard(prev => applySerialLine(prev, line))
          },
          onAudio(pcm) {
            audioTotalsRef.current.frames++
            audioTotalsRef.current.bytes += pcm.length
            const frames = audioTotalsRef.current.frames
            const bytes = audioTotalsRef.current.bytes
            if (frames <= 10 || frames % 8 === 0) {
              setBoard(prev => ({
                ...prev,
                mic: { ...prev.mic, audioFrames: frames, audioBytes: bytes },
              }))
            }
          },
          onScreen(frame) {
            const started = screenRequestAtRef.current
            const roundTripMs = started === null ? null : Math.round(performance.now() - started)
            screenRequestAtRef.current = null
            paintFrame(frame)
            setBoard(prev => applyScreenFrame(prev, frame, roundTripMs))
          },
          onScreenError(error) {
            appendLog(`bench: dropped damaged screen frame: ${error}`)
            setBoard(prev => ({ ...prev, screenErrors: prev.screenErrors + 1 }))
          },
        },
      )
      linkRef.current = link

      transport = factory(
        chunk => link.feed(chunk),
        (status, detail) => {
          setTransportStatus(status)
          setStatusDetail(detail)
          if (status === 'reconnecting') {
            link.resetBuffers()
            appendLog(`bench: ${detail}`)
          } else if (status === 'connected') {
            appendLog(`bench: ${detail}`)
            const reqId = [...crypto.getRandomValues(new Uint8Array(16))]
              .map(b => b.toString(16).padStart(2, '0'))
              .join('')
            void link.type(`@${reqId} status\n`).catch(() => {})
          } else if (status === 'error') {
            appendLog(`bench: ERROR ${detail}`)
          }
        },
      )
      transportRef.current = transport
      setPortLabel(transport.label)
      if (transport instanceof WebSerialTransport) {
        await transport.open()
      } else if (transport instanceof WebSocketSerialTransport) {
        await transport.open()
      }
    },
    [appendLog, paintFrame],
  )

  const connectUsb = useCallback(
    async (allPorts = false) => {
      let port: SerialPort
      try {
        port = await pickWebSerialPort(allPorts)
      } catch (error) {
        const detail = classifySerialError(error)
        setTransportStatus('error')
        setStatusDetail(detail)
        appendLog(`bench: ERROR ${detail}`)
        return
      }
      try {
        await attachTransport(
          (onData, onStatus) => new WebSerialTransport(port, { onData, onStatus }),
        )
      } catch (error) {
        const detail = classifySerialError(error)
        setTransportStatus('error')
        setStatusDetail(detail)
      }
    },
    [appendLog, attachTransport],
  )

  const connectBridge = useCallback(
    async (url = bridgeUrl) => {
      try {
        await attachTransport(
          (onData, onStatus) => new WebSocketSerialTransport(url, { onData, onStatus }),
        )
      } catch (error) {
        const detail = error instanceof Error ? error.message : String(error)
        setTransportStatus('error')
        setStatusDetail(detail)
      }
    },
    [attachTransport, bridgeUrl],
  )

  const disconnect = useCallback(async () => {
    checkAbortRef.current?.abort()
    linkRef.current?.abortWaiters('Disconnected')
    if (transportRef.current) {
      await transportRef.current.close().catch(() => {})
      transportRef.current = null
    }
    setPortLabel('')
    setTransportStatus('idle')
    setStatusDetail('Disconnected. Plug in a board and click Connect.')
  }, [])

  useEffect(() => {
    const param = readBridgeParam()
    if (param && !autoBridgeAttemptedRef.current) {
      autoBridgeAttemptedRef.current = true
      void connectBridge(param)
    }
    return () => {
      checkAbortRef.current?.abort()
      void transportRef.current?.close()
    }
  }, [connectBridge])

  useEffect(() => {
    let active = true
    let misses = 0
    const loop = async () => {
      while (active) {
        const link = linkRef.current
        if (
          !link ||
          transportStatusRef.current !== 'connected' ||
          mirrorPausedRef.current ||
          runningCheckRef.current !== null ||
          document.hidden
        ) {
          await new Promise(resolve => setTimeout(resolve, 250))
          continue
        }
        const started = performance.now()
        screenRequestAtRef.current = started
        try {
          const waiting = link.nextScreen(SCREEN_WAIT_MS)
          await link.requestScreen()
          await waiting
          misses = 0
        } catch {
          misses++
          if (misses >= 3) {
            await new Promise(resolve => setTimeout(resolve, SCREEN_MISS_BACKOFF_MS))
            continue
          }
        }
        const elapsed = performance.now() - started
        await new Promise(resolve => setTimeout(resolve, Math.max(80, SCREEN_POLL_MS - elapsed)))
      }
    }
    void loop()
    return () => {
      active = false
    }
  }, [])

  useEffect(() => {
    const box = logBoxRef.current
    if (!box) return
    const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60
    if (nearBottom) box.scrollTop = box.scrollHeight
  }, [logs])

  const sendRaw = useCallback(
    async (text: string) => {
      const link = linkRef.current
      if (!link || transportStatusRef.current !== 'connected') return
      try {
        await link.type(text)
      } catch (error) {
        appendLog(`bench: send failed: ${(error as Error).message}`)
      }
    },
    [appendLog],
  )

  const refreshFrameOnce = useCallback(async () => {
    const link = linkRef.current
    if (!link || transportStatusRef.current !== 'connected') return
    screenRequestAtRef.current = performance.now()
    try {
      const waiting = link.nextScreen(3000)
      await link.requestScreen()
      await waiting
    } catch (error) {
      appendLog(`bench: screen refresh failed: ${(error as Error).message}`)
    }
  }, [appendLog])

  const savePng = useCallback(() => {
    const canvas = canvasRef.current
    if (!canvas || !hasFrame) return
    const anchor = document.createElement('a')
    anchor.href = canvas.toDataURL('image/png')
    anchor.download = `slate-screen-${board.screen?.frame ?? Date.now()}.png`
    anchor.click()
  }, [board.screen?.frame, hasFrame])

  const probeBoardStatus = useCallback(async () => {
    const reqId = [...crypto.getRandomValues(new Uint8Array(16))]
      .map(b => b.toString(16).padStart(2, '0'))
      .join('')
    await sendRaw(`@${reqId} status\n`)
  }, [sendRaw])

  const triggerCheck = useCallback(
    async (id: CheckId) => {
      const link = linkRef.current
      if (!link || transportStatusRef.current !== 'connected') return
      checkAbortRef.current?.abort()
      const controller = new AbortController()
      checkAbortRef.current = controller
      setRunningCheck(id)
      appendLog(`bench: starting check ${id}`)

      const waitAction = (
        message: string,
        actions: CheckPromptAction[],
        autoActionId?: string,
        autoMs?: number,
      ): Promise<string> => {
        return new Promise<string>((resolve, reject) => {
          const finish = (choice: string) => {
            if (pendingPromptRef.current?.timer) clearTimeout(pendingPromptRef.current.timer)
            pendingPromptRef.current = null
            setResults(prev => ({ ...prev, [id]: { ...prev[id], prompt: undefined } }))
            resolve(choice)
          }
          const timer =
            autoActionId && autoMs
              ? setTimeout(() => finish(autoActionId), autoMs)
              : null
          pendingPromptRef.current = { resolve: finish, timer }
          const onAbort = () => {
            if (timer) clearTimeout(timer)
            pendingPromptRef.current = null
            setResults(prev => ({ ...prev, [id]: { ...prev[id], prompt: undefined } }))
            reject(new Error('Check cancelled'))
          }
          controller.signal.addEventListener('abort', onAbort, { once: true })
          setResults(prev => ({
            ...prev,
            [id]: { ...prev[id], prompt: { message, actions } },
          }))
        })
      }

      const result = await runCheck(id, {
        link,
        lines: () => link.lines,
        audioCount: () => ({ ...audioTotalsRef.current }),
        sendControl: transportRef.current?.sendControl
          ? msg => transportRef.current!.sendControl!(msg)
          : undefined,
        cloud: cloudUrl && cloudToken ? { url: cloudUrl, token: cloudToken } : undefined,
        signal: controller.signal,
        update: patch => {
          setResults(prev => ({ ...prev, [id]: { ...prev[id], ...patch } }))
        },
        waitAction,
        renderSnapshot: renderFrameToDataUrl,
        includeSpeakerTone,
      })

      appendLog(`bench: check ${id} -> ${result.status.toUpperCase()}: ${result.summary}`)
      setRunningCheck(prev => (prev === id ? null : prev))
    },
    [appendLog, cloudToken, cloudUrl, includeSpeakerTone],
  )

  const stopCheck = useCallback(() => {
    checkAbortRef.current?.abort()
    setRunningCheck(null)
  }, [])

  const saveCloudSettings = useCallback(() => {
    sessionStorage.setItem('slate.bench.cloudUrl', cloudUrl)
    sessionStorage.setItem('slate.bench.cloudToken', cloudToken)
    setShowCloudSettings(false)
  }, [cloudToken, cloudUrl])

  const filteredLogs = useMemo(() => {
    const query = logSearch.trim().toLowerCase()
    return logs.filter(entry => {
      if (logFilter !== 'all' && entry.category !== logFilter) return false
      if (query && !entry.line.toLowerCase().includes(query)) return false
      return true
    })
  }, [logFilter, logSearch, logs])

  const passedCount = useMemo(
    () => CHECKS.filter(item => results[item.id].status === 'pass').length,
    [results],
  )

  const connected = transportStatus === 'connected'
  const reconnecting = transportStatus === 'reconnecting'

  const copyLogs = useCallback(async () => {
    const text = filteredLogs.map(entry => `${formatTime(entry.at)}  ${entry.line}`).join('\n')
    try {
      await navigator.clipboard.writeText(text)
      setCopiedLog(true)
      setTimeout(() => setCopiedLog(false), 1500)
    } catch {
      return
    }
  }, [filteredLogs])

  return (
    <div className="bench-shell">
      <Label tone={statusTone(transportStatus)}>
        {transportStatus === 'connected'
          ? `Connected · ${portLabel}`
          : transportStatus === 'reconnecting'
            ? `Reconnecting · ${portLabel}`
            : transportStatus === 'connecting'
              ? 'Connecting'
              : transportStatus === 'error'
                ? 'Connection error'
                : 'Judge bench · Disconnected'}
        {connected && (
          <span className="dim">
            {' · '}
            {board.state}
          </span>
        )}
      </Label>

      <div className="bench-head">
        <div>
          <h1>Judge bench</h1>
          <p className="quiet">
            Live 240x320 portrait TFT mirror, serial log, and one-button graded checks directly over Chrome Web Serial.
          </p>
        </div>
      </div>

      <div className="bench-connect">
        {!connected && !reconnecting ? (
          <>
            <button
              className="pill solid"
              disabled={!supported}
              onClick={() => void connectUsb(false)}
              data-testid="connect-usb"
            >
              Connect USB board
            </button>
            {supported && (
              <button className="pill" onClick={() => void connectUsb(true)}>
                All serial ports
              </button>
            )}
            <button
              className="pill"
              onClick={() => void connectBridge(bridgeUrl)}
              data-testid="connect-bridge"
            >
              Connect simulator bridge
            </button>
          </>
        ) : (
          <button className="pill" onClick={() => void disconnect()} data-testid="disconnect">
            Disconnect
          </button>
        )}
        <button className="pill" onClick={() => setShowCloudSettings(value => !value)}>
          {showCloudSettings ? 'Hide settings' : 'Bridge & cloud settings'}
        </button>
      </div>

      {!supported && (
        <div className="note bad" role="alert">
          <p>
            <strong>Web Serial is not available in this browser.</strong> Open this page in desktop Chrome or Edge to connect directly over USB, or use the local simulator bridge.
          </p>
        </div>
      )}

      {(transportStatus === 'error' || reconnecting) && (
        <div className={`note ${transportStatus === 'error' ? 'bad' : ''}`} role="status" data-testid="connection-banner">
          <p>
            <strong>{reconnecting ? 'Waiting for USB replug.' : 'Could not open serial port.'}</strong>{' '}
            {statusDetail}
          </p>
        </div>
      )}

      {showCloudSettings && (
        <div className="bench-settings">
          <div>
            <label htmlFor="bench-bridge-url">Simulator bridge WebSocket URL</label>
            <input
              id="bench-bridge-url"
              value={bridgeUrl}
              onChange={event => setBridgeUrl(event.target.value)}
              placeholder={DEFAULT_BRIDGE}
            />
          </div>
          <div>
            <label htmlFor="bench-cloud-url">Cloud URL (optional, for task ledger verification)</label>
            <input
              id="bench-cloud-url"
              value={cloudUrl}
              onChange={event => setCloudUrl(event.target.value)}
              placeholder="https://your-experiment-app.modal.run"
            />
          </div>
          <div>
            <label htmlFor="bench-cloud-token">Device bearer token (optional, session only)</label>
            <input
              id="bench-cloud-token"
              type="password"
              value={cloudToken}
              onChange={event => setCloudToken(event.target.value)}
              placeholder="SLATE_DEVICE_TOKEN"
            />
          </div>
          <div style={{ display: 'flex', alignItems: 'flex-end', gap: '8px' }}>
            <button className="pill solid sm" onClick={saveCloudSettings}>
              Save settings
            </button>
            <button className="pill sm" onClick={() => setShowCloudSettings(false)}>
              Close
            </button>
          </div>
        </div>
      )}

      <div className="bench-grid">
        <aside className="bench-left">
          <section className="bench-card">
            <div className="bench-card-head">
              <span className="mono">Live 240x320 TFT</span>
              <span className="mono dim">
                {board.screen ? `#${board.screen.frame}` : 'waiting'}
              </span>
            </div>

            <div className={`bench-bezel ${reconnecting ? 'dimmed' : ''}`}>
              <canvas
                ref={canvasRef}
                width={240}
                height={320}
                style={{ display: hasFrame ? 'block' : 'none' }}
                data-testid="screen-canvas"
              />
              {!hasFrame && (
                <div className="bench-bezel-empty">
                  {connected
                    ? 'Requesting frame buffer (v)...'
                    : 'Connect board to mirror 240x320 portrait TFT'}
                </div>
              )}
              {reconnecting && (
                <div className="bench-bezel-badge">
                  USB unplugged · waiting to reconnect
                </div>
              )}
              {!reconnecting && board.screen?.pattern && (
                <div className="bench-bezel-badge">
                  Color bars on glass (buffer shows orb beneath)
                </div>
              )}
            </div>

            <div className="bench-meta-grid" data-testid="screen-meta">
              <div className="bench-meta-row">
                <span>Size</span>
                <span>{board.screen ? `${board.screen.width}x${board.screen.height}` : '-'}</span>
              </div>
              <div className="bench-meta-row">
                <span>Format</span>
                <span>{board.screen ? `${board.screen.formatName} · ${board.screen.wireBytes} B` : '-'}</span>
              </div>
              <div className="bench-meta-row">
                <span>Trip</span>
                <span>{board.screen?.roundTripMs !== null && board.screen?.roundTripMs !== undefined ? `${board.screen.roundTripMs} ms` : '-'}</span>
              </div>
              <div className="bench-meta-row">
                <span>Errors</span>
                <span>{board.screenErrors}</span>
              </div>
            </div>

            <div className="bench-mini-actions">
              <button className="pill sm" disabled={!connected} onClick={() => void refreshFrameOnce()} data-testid="refresh-frame">
                Refresh (v)
              </button>
              <button className="pill sm" disabled={!connected} onClick={() => setMirrorPaused(p => !p)}>
                {mirrorPaused ? 'Resume' : 'Pause'}
              </button>
              <button className="pill sm" disabled={!hasFrame} onClick={savePng}>
                Save PNG
              </button>
              <button className="pill sm" disabled={!connected} onClick={() => void sendRaw('b')}>
                Bars (b)
              </button>
              <button className="pill sm" disabled={!connected} onClick={() => void sendRaw('u')}>
                Flip (u)
              </button>
              <button className="pill sm" disabled={!connected} onClick={() => void sendRaw('z')}>
                Clear (z)
              </button>
            </div>
          </section>

          <section className="bench-card">
            <div className="bench-card-head">
              <span className="mono">Board state</span>
              <button className="text mono" disabled={!connected} onClick={() => void probeBoardStatus()}>
                Probe
              </button>
            </div>

            <div className="bench-kv" data-testid="board-state">
              <div className="bench-kv-row">
                <span className="bench-kv-key">State</span>
                <span className="bench-kv-val">
                  <span className="bench-swatch" style={{ background: board.orb.color }} />
                  {board.state}
                </span>
              </div>
              <div className="bench-kv-row">
                <span className="bench-kv-key">Network</span>
                <span className="bench-kv-val">
                  {board.net.state === 'up'
                    ? `${board.net.ssid ?? board.net.ip ?? 'up'}${board.net.rssi !== null ? ` (${board.net.rssi} dBm)` : ''}`
                    : board.net.state}
                </span>
              </div>
              <div className="bench-kv-row">
                <span className="bench-kv-key">Cloud</span>
                <span className="bench-kv-val">{board.cloud}</span>
              </div>
              <div className="bench-kv-row">
                <span className="bench-kv-key">Outcome</span>
                <span className="bench-kv-val">
                  {board.outcome ? board.outcome.kind.replace(/_/g, ' ') : 'none'}
                </span>
              </div>
              <div className="bench-kv-row">
                <span className="bench-kv-key">Display FPS</span>
                <span className="bench-kv-val">
                  {board.display.fps !== null ? `${board.display.fps.toFixed(1)} fps` : '-'}
                </span>
              </div>
              <div className="bench-kv-row">
                <span className="bench-kv-key">Mic RMS</span>
                <span className="bench-kv-val">
                  {Math.round(board.mic.rms)} · {board.mic.audioFrames} pkt
                </span>
              </div>
            </div>

            <div className="bench-meter" aria-hidden="true">
              <div
                className="bench-meter-fill"
                style={{ width: `${Math.min(100, Math.round((board.mic.rms / 2500) * 100))}%` }}
              />
            </div>

            {board.approval.state === 'pending' && (
              <div className="bench-approval" data-testid="pending-approval">
                <div className="mono">Pending approval · {board.approval.requestId}</div>
                <p>{board.approval.command || 'Action waiting for approval'}</p>
                <div className="bench-mini-actions">
                  <button className="pill solid sm" disabled={!connected} onClick={() => void sendRaw('y')}>
                    Approve (y)
                  </button>
                  <button className="pill sm" disabled={!connected} onClick={() => void sendRaw('n')}>
                    Decline (n)
                  </button>
                </div>
              </div>
            )}

            <div className="bench-mini-actions" style={{ marginTop: '14px' }}>
              <button className="pill sm" disabled={!connected} onClick={() => void sendRaw('1')}>
                Listen (1)
              </button>
              <button className="pill sm" disabled={!connected} onClick={() => void sendRaw('2')}>
                Mute (2)
              </button>
              <button className="pill sm" disabled={!connected} onClick={() => void sendRaw('0')}>
                Idle (0)
              </button>
              <button className="pill sm" disabled={!connected} onClick={() => void sendRaw('t')}>
                Tone (t)
              </button>
            </div>
          </section>
        </aside>

        <div className="bench-right">
          <section>
            <div className="bench-section-head">
              <h2>Graded checks</h2>
              <div style={{ display: 'flex', alignItems: 'center', gap: '16px', flexWrap: 'wrap' }}>
                <label className="bench-toggle">
                  <input
                    type="checkbox"
                    checked={includeSpeakerTone}
                    onChange={event => setIncludeSpeakerTone(event.target.checked)}
                  />
                  Include speaker tone (t) in PCB check
                </label>
                <span className="mono dim">
                  {passedCount} / {CHECKS.length} passed
                </span>
              </div>
            </div>

            <ul className="tiles">
              {CHECKS.map(item => {
                const res = results[item.id]
                const isRunning = runningCheck === item.id
                const dotClass =
                  res.status === 'pass'
                    ? 'good'
                    : res.status === 'fail'
                      ? 'bad'
                      : isRunning
                        ? 'working'
                        : 'off'
                return (
                  <li key={item.id} className="bench-check" data-testid={`check-${item.id}`} data-status={res.status}>
                    <div className="bench-check-top">
                      <div className="bench-check-title">
                        <span aria-hidden="true" className={`dot ${dotClass}`} />
                        <strong>{item.title}</strong>
                        <span className="bench-badge">{item.requirement}</span>
                        {res.status !== 'idle' && (
                          <span className={`bench-badge ${res.status}`}>
                            {res.status === 'running' ? res.step || 'Running' : res.status}
                          </span>
                        )}
                      </div>
                      {isRunning ? (
                        <button className="pill sm" onClick={stopCheck}>
                          Stop
                        </button>
                      ) : (
                        <button
                          className={`pill sm ${res.status === 'idle' ? 'solid' : ''}`}
                          disabled={!connected || runningCheck !== null}
                          onClick={() => void triggerCheck(item.id)}
                          data-testid={`run-${item.id}`}
                        >
                          {res.status === 'idle' ? 'Run' : 'Re-run'}
                        </button>
                      )}
                    </div>

                    <p className="bench-check-desc">{item.description}</p>

                    {res.prompt && (
                      <div className="bench-prompt" role="status">
                        <p>{res.prompt.message}</p>
                        <div className="bench-mini-actions">
                          {res.prompt.actions.map(action => (
                            <button
                              key={action.id}
                              className={`pill sm ${action.solid ? 'solid' : ''}`}
                              onClick={() => pendingPromptRef.current?.resolve(action.id)}
                              data-testid={`prompt-${action.id}`}
                            >
                              {action.label}
                            </button>
                          ))}
                        </div>
                      </div>
                    )}

                    {(res.summary || res.evidence.length > 0 || (res.pcbItems && res.pcbItems.length > 0)) && (
                      <div className="bench-result">
                        {res.summary && (
                          <p className={`bench-result-summary ${res.status}`}>
                            {res.summary}
                          </p>
                        )}
                        {res.evidence.length > 0 && (
                          <ul className="bench-evidence">
                            {res.evidence.map((line, index) => (
                              <li key={index}>{line}</li>
                            ))}
                          </ul>
                        )}
                        {res.pcbItems && res.pcbItems.length > 0 && (
                          <ul className="bench-pcb-list">
                            {res.pcbItems.map(pcb => (
                              <li key={pcb.name} className="bench-pcb-row">
                                <span className={`bench-badge ${pcb.status}`}>{pcb.status}</span>
                                <strong>{pcb.name}</strong>
                                <span>{pcb.detail}</span>
                                {pcb.confirm && (
                                  <span className="bench-pcb-confirm">Confirm by hand: {pcb.confirm}</span>
                                )}
                              </li>
                            ))}
                          </ul>
                        )}
                        {res.snapshots.length > 0 && (
                          <div className="bench-thumbs">
                            {res.snapshots.map((snap, index) => (
                              <figure key={index} className="bench-thumb">
                                {snap.dataUrl && <img src={snap.dataUrl} alt={snap.label} />}
                                <figcaption>
                                  {snap.label} (#{snap.frame.frame})
                                </figcaption>
                              </figure>
                            ))}
                          </div>
                        )}
                      </div>
                    )}
                  </li>
                )
              })}
            </ul>
          </section>

          <section className="bench-card">
            <div className="bench-section-head">
              <span className="mono">Serial log · {filteredLogs.length} lines</span>
              <div className="bench-mini-actions">
                <button className="pill sm" onClick={() => void copyLogs()}>
                  {copiedLog ? 'Copied' : 'Copy'}
                </button>
                <button className="pill sm" onClick={() => setLogs([])}>
                  Clear
                </button>
              </div>
            </div>

            <div className="bench-log-controls">
              <div className="tabs" role="tablist" style={{ margin: 0 }}>
                {(['all', 'state', 'cloud', 'screen', 'mic', 'pcb', 'error'] as const).map(tab => (
                  <button
                    key={tab}
                    role="tab"
                    aria-selected={logFilter === tab}
                    onClick={() => setLogFilter(tab)}
                  >
                    {tab}
                  </button>
                ))}
              </div>
              <input
                value={logSearch}
                onChange={event => setLogSearch(event.target.value)}
                placeholder="Filter lines..."
                aria-label="Filter serial log lines"
              />
            </div>

            <div className="bench-log-box" ref={logBoxRef} data-testid="serial-log">
              {filteredLogs.length === 0 ? (
                <div className="bench-log-ts">No serial lines yet.</div>
              ) : (
                filteredLogs.map(entry => (
                  <div key={entry.id} className={`bench-log-line ${entry.category}`}>
                    <span className="bench-log-ts">{formatTime(entry.at)}</span>
                    <span>{entry.line}</span>
                  </div>
                ))
              )}
            </div>

            <form
              className="bench-cmd-form"
              onSubmit={event => {
                event.preventDefault()
                if (!rawCommand) return
                const payload =
                  rawCommand.startsWith('!') || rawCommand.startsWith('@') || rawCommand.startsWith('%')
                    ? `${rawCommand}\n`
                    : rawCommand
                void sendRaw(payload)
                setRawCommand('')
              }}
            >
              <input
                value={rawCommand}
                onChange={event => setRawCommand(event.target.value)}
                placeholder="Send key (0-5, v, b, u, t, y, n, z) or command (!net scan, @id status)"
                disabled={!connected}
              />
              <button className="pill sm" type="submit" disabled={!connected || !rawCommand}>
                Send
              </button>
            </form>
          </section>
        </div>
      </div>
    </div>
  )
}
