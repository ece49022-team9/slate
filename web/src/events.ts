export type SlateEvent =
  | { type: 'device'; device_id: string; online: boolean }
  | { type: 'devices' }
  | { type: 'claim'; id?: string; status?: string }
  | { type: 'turn'; device_id: string; turn_id: string; transcript: string; reply: string; online: boolean }
  | { type: 'settings'; device_id: string; volume: number; muted: boolean }
  | { type: 'reconnect' }

type Listener = (event: SlateEvent) => void

class EventStream {
  private listeners = new Set<Listener>()
  private source: EventSource | null = null
  private listening = false
  connected = false

  private emit(event: SlateEvent): void {
    for (const listener of this.listeners) listener(event)
  }

  private open(): void {
    if (this.source || this.listeners.size === 0 || typeof EventSource === 'undefined') return
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
    if (typeof navigator !== 'undefined' && !navigator.onLine) return
    const source = new EventSource('/api/events')
    this.source = source
    source.onopen = () => {
      const wasConnected = this.connected
      this.connected = true
      if (!wasConnected) this.emit({ type: 'reconnect' })
    }
    source.onmessage = message => {
      try {
        this.emit(JSON.parse(message.data) as SlateEvent)
      } catch {
        return
      }
    }
    source.onerror = () => {
      this.connected = false
      if (source.readyState === EventSource.CLOSED && this.source === source) {
        console.warn('slate.events: stream closed by the server or proxy; reopening once the service answers again')
        this.source = null
      }
    }
  }

  private close(): void {
    if (!this.source) return
    this.source.close()
    this.source = null
    this.connected = false
  }

  private bindWindow(): void {
    if (this.listening || typeof window === 'undefined') return
    this.listening = true
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'hidden') this.close()
      else this.open()
    })
    window.addEventListener('online', () => this.open())
    window.addEventListener('slate-network', event => {
      if ((event as CustomEvent<boolean>).detail) this.open()
    })
    window.addEventListener('offline', () => this.close())
    window.addEventListener('slate-signed-out', () => this.close())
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
