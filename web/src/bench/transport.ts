export const SERIAL_FILTERS: SerialPortFilter[] = [
  { usbVendorId: 0x303a },
  { usbVendorId: 0x10c4 },
  { usbVendorId: 0x1a86 },
]

export const BAUD_RATE = 921600

export type TransportStatus = 'idle' | 'connecting' | 'connected' | 'reconnecting' | 'closed' | 'error'

export type TransportCallbacks = {
  onData: (chunk: Uint8Array) => void
  onStatus: (status: TransportStatus, detail: string) => void
  onControl?: (message: Record<string, unknown>) => void
}

export interface SerialByteTransport {
  readonly kind: 'webserial' | 'bridge'
  readonly label: string
  send(data: Uint8Array): Promise<void>
  sendControl?(message: Record<string, unknown>): Promise<void>
  close(): Promise<void>
}

export function webSerialSupported(): boolean {
  return typeof navigator !== 'undefined' && 'serial' in navigator
}

export function describePort(port: SerialPort): string {
  const info = port.getInfo()
  if (info.usbVendorId !== undefined && info.usbProductId !== undefined) {
    const vid = info.usbVendorId.toString(16).padStart(4, '0')
    const pid = info.usbProductId.toString(16).padStart(4, '0')
    const vendor =
      info.usbVendorId === 0x303a
        ? 'Espressif USB'
        : info.usbVendorId === 0x10c4
          ? 'Silicon Labs UART'
          : info.usbVendorId === 0x1a86
            ? 'WCH UART'
            : 'USB serial'
    return `${vendor} (${vid}:${pid})`
  }
  return 'USB serial port'
}

export function classifySerialError(error: unknown): string {
  const name = error instanceof Error ? error.name : ''
  const message = error instanceof Error ? error.message : String(error)
  const lower = message.toLowerCase()
  if (name === 'NotFoundError') {
    return 'No port selected.'
  }
  if (
    name === 'NetworkError' ||
    name === 'InvalidStateError' ||
    lower.includes('failed to open serial port') ||
    lower.includes('already open') ||
    lower.includes('resource busy') ||
    lower.includes('access denied')
  ) {
    return 'Port is busy. Another process such as make demo or make monitor is holding it; stop that process and click Connect again.'
  }
  if (name === 'SecurityError') {
    return 'Chrome blocked Web Serial access. Open this page over localhost or HTTPS.'
  }
  return message || 'Serial connection failed.'
}

export async function pickWebSerialPort(allPorts = false): Promise<SerialPort> {
  if (!webSerialSupported()) {
    throw new Error('Web Serial requires desktop Chrome or Edge.')
  }
  return await navigator.serial.requestPort(allPorts ? {} : { filters: SERIAL_FILTERS })
}

export class WebSerialTransport implements SerialByteTransport {
  readonly kind = 'webserial'
  label: string
  private port: SerialPort
  private portInfo: SerialPortInfo
  private callbacks: TransportCallbacks
  private reader: ReadableStreamDefaultReader<Uint8Array> | null = null
  private writeQueue: Promise<void> = Promise.resolve()
  private closed = false
  private reconnecting = false
  private reconnectTimer: ReturnType<typeof setInterval> | null = null
  private serialApi: Serial | undefined

  constructor(port: SerialPort, callbacks: TransportCallbacks, serialApi?: Serial) {
    this.port = port
    this.portInfo = port.getInfo()
    this.label = describePort(port)
    this.callbacks = callbacks
    this.serialApi = serialApi ?? (typeof navigator !== 'undefined' ? navigator.serial : undefined)
  }

  private onDisconnectEvent = (event: Event): void => {
    const target = event.target as SerialPort | null
    if (this.closed || (target && target !== this.port)) return
    void this.beginReconnect('USB cable unplugged. Plug the board back in to resume automatically.')
  }

  private onConnectEvent = (event: Event): void => {
    if (this.closed || !this.reconnecting) return
    const candidate = event.target as SerialPort | null
    if (candidate && this.matchesPort(candidate)) {
      void this.attemptReopen(candidate)
    } else {
      void this.pollAuthorizedPorts()
    }
  }

  async open(): Promise<void> {
    this.callbacks.onStatus('connecting', `Opening ${this.label} at ${BAUD_RATE} baud`)
    try {
      await this.openPort(this.port)
    } catch (error) {
      const detail = classifySerialError(error)
      this.callbacks.onStatus('error', detail)
      throw new Error(detail)
    }
    this.serialApi?.addEventListener('disconnect', this.onDisconnectEvent)
    this.serialApi?.addEventListener('connect', this.onConnectEvent)
    this.callbacks.onStatus('connected', `${this.label} open at ${BAUD_RATE} baud`)
    void this.readLoop()
  }

  private async openPort(port: SerialPort): Promise<void> {
    await port.open({ baudRate: BAUD_RATE, bufferSize: 65536 })
    try {
      await port.setSignals({ dataTerminalReady: true, requestToSend: false })
    } catch {
      return
    }
  }

  private matchesPort(candidate: SerialPort): boolean {
    if (candidate === this.port) return true
    const info = candidate.getInfo()
    if (this.portInfo.usbVendorId !== undefined && this.portInfo.usbProductId !== undefined) {
      return (
        info.usbVendorId === this.portInfo.usbVendorId &&
        info.usbProductId === this.portInfo.usbProductId
      )
    }
    return true
  }

  private async readLoop(): Promise<void> {
    const currentPort = this.port
    try {
      while (!this.closed && currentPort === this.port && currentPort.readable) {
        this.reader = currentPort.readable.getReader()
        try {
          for (;;) {
            const { value, done } = await this.reader.read()
            if (done) break
            if (value && value.length > 0) this.callbacks.onData(value)
          }
        } finally {
          try {
            this.reader.releaseLock()
          } catch {
            this.reader = null
          }
          this.reader = null
        }
        if (!this.closed && currentPort === this.port) break
      }
    } catch {
      if (this.closed) return
    }
    if (!this.closed && currentPort === this.port && !this.reconnecting) {
      await this.beginReconnect('USB serial link dropped. Waiting for the board to come back.')
    }
  }

  private async beginReconnect(reason: string): Promise<void> {
    if (this.closed || this.reconnecting) return
    this.reconnecting = true
    this.callbacks.onStatus('reconnecting', reason)
    await this.releaseCurrentPort()
    this.startReconnectPoll()
  }

  private async releaseCurrentPort(): Promise<void> {
    try {
      await this.reader?.cancel()
    } catch {
      this.reader = null
    }
    try {
      this.reader?.releaseLock()
    } catch {
      this.reader = null
    }
    this.reader = null
    try {
      await this.port.close()
    } catch {
      return
    }
  }

  private startReconnectPoll(): void {
    this.stopReconnectPoll()
    this.reconnectTimer = setInterval(() => {
      void this.pollAuthorizedPorts()
    }, 1500)
  }

  private stopReconnectPoll(): void {
    if (this.reconnectTimer !== null) {
      clearInterval(this.reconnectTimer)
      this.reconnectTimer = null
    }
  }

  private async pollAuthorizedPorts(): Promise<void> {
    if (this.closed || !this.reconnecting || !this.serialApi) return
    try {
      const ports = await this.serialApi.getPorts()
      const match = ports.find(candidate => this.matchesPort(candidate)) ?? (ports.length === 1 ? ports[0] : undefined)
      if (match) await this.attemptReopen(match)
    } catch {
      return
    }
  }

  private async attemptReopen(candidate: SerialPort): Promise<void> {
    if (this.closed || !this.reconnecting) return
    try {
      await this.openPort(candidate)
    } catch {
      return
    }
    this.port = candidate
    this.portInfo = candidate.getInfo()
    this.label = describePort(candidate)
    this.reconnecting = false
    this.stopReconnectPoll()
    this.callbacks.onStatus('connected', `Reconnected to ${this.label}`)
    void this.readLoop()
  }

  send(data: Uint8Array): Promise<void> {
    const payload = data.slice()
    const op = this.writeQueue.then(async () => {
      if (this.closed || this.reconnecting || !this.port.writable) {
        throw new Error('Serial port is not connected.')
      }
      const writer = this.port.writable.getWriter()
      try {
        await writer.write(payload)
      } finally {
        writer.releaseLock()
      }
    })
    this.writeQueue = op.catch(() => {})
    return op
  }

  async close(): Promise<void> {
    if (this.closed) return
    this.closed = true
    this.reconnecting = false
    this.stopReconnectPoll()
    this.serialApi?.removeEventListener('disconnect', this.onDisconnectEvent)
    this.serialApi?.removeEventListener('connect', this.onConnectEvent)
    await this.releaseCurrentPort()
    this.callbacks.onStatus('closed', 'Disconnected')
  }
}

export class WebSocketSerialTransport implements SerialByteTransport {
  readonly kind = 'bridge'
  readonly label: string
  private url: string
  private callbacks: TransportCallbacks
  private socket: WebSocket | null = null
  private closed = false

  constructor(url: string, callbacks: TransportCallbacks) {
    this.url = url
    this.label = `Simulator bridge (${url.replace(/^wss?:\/\//, '')})`
    this.callbacks = callbacks
  }

  async open(): Promise<void> {
    this.callbacks.onStatus('connecting', `Connecting to ${this.url}`)
    await new Promise<void>((resolve, reject) => {
      const socket = new WebSocket(this.url)
      socket.binaryType = 'arraybuffer'
      let settled = false
      socket.addEventListener('open', () => {
        settled = true
        this.socket = socket
        this.callbacks.onStatus('connected', `Connected to ${this.label}`)
        resolve()
      })
      socket.addEventListener('message', event => {
        if (event.data instanceof ArrayBuffer) {
          this.callbacks.onData(new Uint8Array(event.data))
          return
        }
        if (typeof event.data === 'string') {
          try {
            const parsed = JSON.parse(event.data) as Record<string, unknown>
            this.callbacks.onControl?.(parsed)
          } catch {
            return
          }
        }
      })
      socket.addEventListener('error', () => {
        if (!settled) {
          settled = true
          const detail = `Could not reach simulator bridge at ${this.url}. Start it with uv run python -m slate.bench_bridge.`
          this.callbacks.onStatus('error', detail)
          reject(new Error(detail))
        }
      })
      socket.addEventListener('close', () => {
        if (!this.closed) {
          this.callbacks.onStatus('closed', 'Simulator bridge disconnected')
        }
      })
    })
  }

  async send(data: Uint8Array): Promise<void> {
    if (this.closed || !this.socket || this.socket.readyState !== WebSocket.OPEN) {
      throw new Error('Simulator bridge is not connected.')
    }
    this.socket.send(data.slice())
  }

  async sendControl(message: Record<string, unknown>): Promise<void> {
    if (this.closed || !this.socket || this.socket.readyState !== WebSocket.OPEN) {
      throw new Error('Simulator bridge is not connected.')
    }
    this.socket.send(JSON.stringify(message))
  }

  async close(): Promise<void> {
    if (this.closed) return
    this.closed = true
    try {
      this.socket?.close()
    } catch {
      return
    }
    this.callbacks.onStatus('closed', 'Disconnected')
  }
}
