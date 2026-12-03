import type { TurnCard } from './api.ts'
import { retryDelay } from './retry.ts'

export type SlateEvent =
  | { type: 'device'; device_id: string; online: boolean }
  | { type: 'devices' }
  | { type: 'memory' }
  | { type: 'claim'; id?: string; status?: string }
  | { type: 'turn'; device_id: string; turn_id: string; transcript: string; reply: string; online: boolean; card?: TurnCard }
  | { type: 'settings'; device_id: string; volume: number; muted: boolean }
  | { type: 'approvals' }
  | { type: 'tasks' }
  | { type: 'browser'; online: boolean; active: boolean; held: boolean; page: { title: string; url: string } | null }
  | { type: 'reconnect' }

type Listener = (event: SlateEvent) => void

export class EventStream {
  private listeners = new Set<Listener>()
  private socket: WebSocket | null = null
  private timer: ReturnType<typeof setTimeout> | undefined
  private failures = 0
  connected = false

  constructor() {
    if (typeof window === 'undefined') return
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) this.close()
      else this.open()
    })
    window.addEventListener('online', () => this.open())
    window.addEventListener('slate-network', event => {
      if ((event as CustomEvent<boolean>).detail) this.open()
    })
    window.addEventListener('offline', () => this.close())
    window.addEventListener('slate-signed-out', () => this.close())
  }

  private emit(event: SlateEvent): void {
    for (const listener of this.listeners) listener(event)
  }

  private later(run: () => void, ms: number): void {
    clearTimeout(this.timer)
    this.timer = setTimeout(run, ms)
  }

  private open(): void {
    if (this.socket || !this.listeners.size || document.hidden || !navigator.onLine) return
    const socket = new WebSocket(`${location.origin.replace('http', 'ws')}/api/events`)
    this.socket = socket
    const alive = () => this.later(() => this.lost(), 60_000)
    socket.onopen = () => {
      if (socket !== this.socket) return
      alive()
      if (this.connected) return
      this.connected = true
      this.emit({ type: 'reconnect' })
    }
    socket.onmessage = message => {
      if (socket !== this.socket) return
      this.failures = 0
      alive()
      let event: { type?: unknown }
      try {
        event = JSON.parse(message.data)
      } catch {
        return
      }
      if (event.type === 'signed_out') this.close()
      else if (event.type !== 'ping') this.emit(event as SlateEvent)
    }
    socket.onclose = () => {
      if (socket === this.socket) this.lost()
    }
  }

  private lost(): void {
    console.warn('slate.events: retrying')
    this.drop()
    this.later(() => this.open(), retryDelay(this.failures++))
  }

  private drop(): void {
    this.connected = false
    this.socket?.close()
    this.socket = null
  }

  private close(): void {
    clearTimeout(this.timer)
    this.failures = 0
    this.drop()
  }

  subscribe(listener: Listener): () => void {
    this.listeners.add(listener)
    this.open()
    return () => {
      this.listeners.delete(listener)
      if (this.listeners.size === 0) this.close()
    }
  }
}

export const events = new EventStream()
