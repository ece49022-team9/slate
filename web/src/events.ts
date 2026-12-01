export type SlateEvent =
  | { type: 'device'; device_id: string; online: boolean }
  | { type: 'devices' }
  | { type: 'claim'; id?: string; status?: string }
  | { type: 'turn'; device_id: string; turn_id: string; transcript: string; reply: string; online: boolean }
  | { type: 'reconnect' }

type Listener = (event: SlateEvent) => void

export type EventSocket = Pick<WebSocket, 'onopen' | 'onmessage' | 'onclose' | 'onerror' | 'close'>

export type EventEnvironment = {
  connect(url: string): EventSocket | null
  url(): string
  visible(): boolean
  online(): boolean
  setTimer(run: () => void, ms: number): unknown
  clearTimer(timer: unknown): void
  random(): number
  listen(target: 'document' | 'window', name: string, handler: (event?: Event) => void): void
}

export const RETRY_FIRST_MS = 1000
export const RETRY_LONGEST_MS = 30_000
export const SILENT_MS = 60_000

function browserEnvironment(): EventEnvironment {
  return {
    connect: url => (typeof WebSocket === 'undefined' ? null : new WebSocket(url)),
    url: () => `${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/events`,
    visible: () => typeof document === 'undefined' || document.visibilityState !== 'hidden',
    online: () => typeof navigator === 'undefined' || navigator.onLine,
    setTimer: (run, ms) => setTimeout(run, ms),
    clearTimer: timer => clearTimeout(timer as ReturnType<typeof setTimeout>),
    random: () => Math.random(),
    listen: (target, name, handler) => {
      if (typeof window === 'undefined') return
      if (target === 'document') document.addEventListener(name, handler)
      else window.addEventListener(name, handler)
    },
  }
}

export class EventStream {
  private environment: EventEnvironment
  private listeners = new Set<Listener>()
  private socket: EventSocket | null = null
  private retry: unknown = null
  private silence: unknown = null
  private failures = 0
  private listening = false
  connected = false

  constructor(environment: EventEnvironment = browserEnvironment()) {
    this.environment = environment
  }

  private emit(event: SlateEvent): void {
    for (const listener of this.listeners) listener(event)
  }

  private open(): void {
    if (this.socket || this.listeners.size === 0) return
    if (!this.environment.visible() || !this.environment.online()) return
    this.cancelRetry()
    const socket = this.environment.connect(this.environment.url())
    if (!socket) return
    this.socket = socket
    socket.onopen = () => {
      if (socket !== this.socket) return
      this.watch()
      const wasConnected = this.connected
      this.connected = true
      if (!wasConnected) this.emit({ type: 'reconnect' })
    }
    socket.onmessage = message => {
      if (socket !== this.socket) return
      this.failures = 0
      this.watch()
      let event: { type?: unknown }
      try {
        event = JSON.parse(String(message.data))
      } catch {
        return
      }
      if (event.type === 'ping') return
      if (event.type === 'signed_out') {
        this.drop()
        return
      }
      this.emit(event as SlateEvent)
    }
    socket.onclose = () => {
      if (socket !== this.socket) return
      console.warn('slate.events: socket closed by the server or proxy; reopening once the service answers again')
      this.drop()
      this.retryLater()
    }
    socket.onerror = () => {
      if (socket === this.socket) this.connected = false
    }
  }

  private watch(): void {
    if (this.silence !== null) this.environment.clearTimer(this.silence)
    this.silence = this.environment.setTimer(() => {
      this.silence = null
      this.drop()
      this.retryLater()
    }, SILENT_MS)
  }

  private drop(): void {
    if (this.silence !== null) this.environment.clearTimer(this.silence)
    this.silence = null
    this.connected = false
    const socket = this.socket
    this.socket = null
    if (!socket) return
    socket.onopen = null
    socket.onmessage = null
    socket.onclose = null
    socket.onerror = null
    socket.close(1000)
  }

  private retryLater(): void {
    if (this.retry !== null) return
    const ceiling = Math.min(RETRY_LONGEST_MS, RETRY_FIRST_MS * 2 ** this.failures)
    this.failures += 1
    this.retry = this.environment.setTimer(() => {
      this.retry = null
      this.open()
    }, ceiling / 2 + (ceiling / 2) * this.environment.random())
  }

  private cancelRetry(): void {
    if (this.retry !== null) this.environment.clearTimer(this.retry)
    this.retry = null
  }

  private close(): void {
    this.cancelRetry()
    this.failures = 0
    this.drop()
  }

  private bindWindow(): void {
    if (this.listening) return
    this.listening = true
    this.environment.listen('document', 'visibilitychange', () => {
      if (this.environment.visible()) this.open()
      else this.close()
    })
    this.environment.listen('window', 'online', () => this.open())
    this.environment.listen('window', 'slate-network', event => {
      if ((event as CustomEvent<boolean> | undefined)?.detail) this.open()
    })
    this.environment.listen('window', 'offline', () => this.close())
    this.environment.listen('window', 'slate-signed-out', () => this.close())
  }

  subscribe(listener: Listener): () => void {
    this.bindWindow()
    this.listeners.add(listener)
    this.open()
    return () => {
      this.listeners.delete(listener)
      if (this.listeners.size === 0) this.close()
    }
  }
}

export const events = new EventStream()
