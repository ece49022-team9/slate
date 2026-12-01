import { REQUEST, scan, type ScreenFrame } from './screenFrame.ts'

export type SerialLinkHandlers = {
  onLine?: (line: string) => void
  onAudio?: (pcm: Uint8Array) => void
  onScreen?: (frame: ScreenFrame) => void
  onScreenError?: (error: string) => void
}

type LineWaiter = {
  match: (line: string) => boolean
  resolve: (line: string) => void
  reject: (error: Error) => void
  timer: ReturnType<typeof setTimeout>
}

type ScreenWaiter = {
  resolve: (frame: ScreenFrame) => void
  reject: (error: Error) => void
  timer: ReturnType<typeof setTimeout>
}

const decoder = new TextDecoder('utf-8')
const encoder = new TextEncoder()

export class SerialLink {
  readonly lines: string[] = []
  readonly audio: Uint8Array[] = []
  readonly screenErrors: string[] = []
  screen: ScreenFrame | null = null
  screens = 0
  private buffer: Uint8Array<ArrayBuffer> = new Uint8Array(0)
  private text: Uint8Array<ArrayBuffer> = new Uint8Array(0)
  private lineWaiters: LineWaiter[] = []
  private screenWaiters: ScreenWaiter[] = []
  private sendBytes: (data: Uint8Array) => Promise<void> | void
  private handlers: SerialLinkHandlers
  private maxLines: number
  private retainAudio: boolean

  constructor(
    send: (data: Uint8Array) => Promise<void> | void,
    handlers: SerialLinkHandlers = {},
    options: { maxLines?: number; retainAudio?: boolean } = {},
  ) {
    this.sendBytes = send
    this.handlers = handlers
    this.maxLines = options.maxLines ?? 4000
    this.retainAudio = options.retainAudio ?? false
  }

  feed(chunk: Uint8Array): void {
    if (!chunk.length) return
    this.buffer = concat(this.buffer, chunk)
    while (this.buffer.length > 0) {
      const first = this.buffer[0]
      if (first === 0) {
        if (this.buffer.length < 3) return
        const size = this.buffer[1] | (this.buffer[2] << 8)
        if (!size) {
          this.buffer = this.buffer.subarray(1)
          continue
        }
        if (this.buffer.length < 3 + size) return
        const frame = this.buffer.slice(3, 3 + size)
        this.buffer = this.buffer.subarray(3 + size)
        if (this.retainAudio) this.audio.push(frame)
        this.handlers.onAudio?.(frame)
        continue
      }
      if (first === 1) {
        const result = scan(this.buffer)
        if (result.kind === 'more') return
        this.buffer = this.buffer.subarray(result.size)
        if (result.frame) {
          this.emitScreen(result.frame)
        } else if (result.error) {
          this.emitScreenError(result.error)
        }
        continue
      }
      const end = nextStop(this.buffer)
      if (end > 0) {
        this.text = concat(this.text, this.buffer.subarray(0, end))
        this.buffer = this.buffer.subarray(end)
      }
      if (this.buffer.length > 0 && this.buffer[0] === 0x0a) {
        this.buffer = this.buffer.subarray(1)
        const line = decoder.decode(this.text).replace(/\r$/, '')
        this.text = new Uint8Array(0)
        this.emitLine(line)
      }
    }
  }

  private emitLine(line: string): void {
    this.lines.push(line)
    if (this.lines.length > this.maxLines) {
      this.lines.splice(0, this.lines.length - this.maxLines)
    }
    this.handlers.onLine?.(line)
    const remaining: LineWaiter[] = []
    for (const waiter of this.lineWaiters) {
      if (waiter.match(line)) {
        clearTimeout(waiter.timer)
        waiter.resolve(line)
      } else {
        remaining.push(waiter)
      }
    }
    this.lineWaiters = remaining
  }

  private emitScreen(frame: ScreenFrame): void {
    this.screen = frame
    this.screens++
    this.handlers.onScreen?.(frame)
    const waiters = this.screenWaiters
    this.screenWaiters = []
    for (const waiter of waiters) {
      clearTimeout(waiter.timer)
      waiter.resolve(frame)
    }
  }

  private emitScreenError(error: string): void {
    this.screenErrors.push(error)
    this.handlers.onScreenError?.(error)
  }

  async send(data: Uint8Array): Promise<void> {
    await this.sendBytes(data)
  }

  async type(text: string): Promise<void> {
    await this.sendBytes(encoder.encode(text))
  }

  async requestScreen(): Promise<void> {
    await this.sendBytes(REQUEST)
  }

  waitFor(match: string | RegExp | ((line: string) => boolean), timeoutMs = 10_000): Promise<string> {
    const predicate =
      typeof match === 'string'
        ? (line: string) => line.includes(match)
        : match instanceof RegExp
          ? (line: string) => match.test(line)
          : match
    return new Promise((resolve, reject) => {
      const waiter: LineWaiter = {
        match: predicate,
        resolve,
        reject,
        timer: setTimeout(() => {
          this.lineWaiters = this.lineWaiters.filter(item => item !== waiter)
          reject(new Error(`Timed out waiting for serial line (${String(match)})`))
        }, timeoutMs),
      }
      this.lineWaiters.push(waiter)
    })
  }

  nextScreen(timeoutMs = 5_000): Promise<ScreenFrame> {
    return new Promise((resolve, reject) => {
      const waiter: ScreenWaiter = {
        resolve,
        reject,
        timer: setTimeout(() => {
          this.screenWaiters = this.screenWaiters.filter(item => item !== waiter)
          reject(new Error(`Timed out waiting for screen frame after ${timeoutMs} ms`))
        }, timeoutMs),
      }
      this.screenWaiters.push(waiter)
    })
  }

  abortWaiters(reason: string): void {
    const error = new Error(reason)
    for (const waiter of this.lineWaiters) {
      clearTimeout(waiter.timer)
      waiter.reject(error)
    }
    this.lineWaiters = []
    for (const waiter of this.screenWaiters) {
      clearTimeout(waiter.timer)
      waiter.reject(error)
    }
    this.screenWaiters = []
  }

  resetBuffers(): void {
    this.buffer = new Uint8Array(0)
    this.text = new Uint8Array(0)
  }
}

function nextStop(buffer: Uint8Array): number {
  for (let i = 0; i < buffer.length; i++) {
    const b = buffer[i]
    if (b === 0 || b === 1 || b === 0x0a) return i
  }
  return buffer.length
}

function concat(a: Uint8Array, b: Uint8Array): Uint8Array<ArrayBuffer> {
  const out = new Uint8Array(a.length + b.length)
  out.set(a, 0)
  out.set(b, a.length)
  return out
}
