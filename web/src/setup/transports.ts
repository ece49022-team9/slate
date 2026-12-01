import { LineBuffer, chunks } from './protocol.ts'

export const SERVICE = '5a7e0001-6a1b-4c3e-9f5d-8b2c1e0d4a10'
export const COMMAND = '5a7e0002-6a1b-4c3e-9f5d-8b2c1e0d4a10'
export const STATUS = '5a7e0003-6a1b-4c3e-9f5d-8b2c1e0d4a10'
const WRITE_CHUNK = 180
const PAIRING_MS = 90_000
const SERIAL_PREFIX = 'slate.setup: '
const ESPRESSIF = 0x303a
const SILICON_LABS = 0x10c4
const WCH = 0x1a86

export type TransportKind = 'bluetooth' | 'serial' | 'demo' | 'bridge'

export interface Transport {
  readonly kind: TransportKind
  readonly name: string
  onLine: (line: string) => void
  onClose: (reason: string) => void
  send(line: string): Promise<void>
  close(): Promise<void>
}

export type Support = { bluetooth: boolean; serial: boolean; ios: boolean }

export async function support(): Promise<Support> {
  const ios = /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
  let bluetooth = 'bluetooth' in navigator
  if (bluetooth) {
    try {
      bluetooth = await navigator.bluetooth.getAvailability()
    } catch {
      bluetooth = false
    }
  }
  return { bluetooth, serial: 'serial' in navigator, ios }
}

function sleep(ms: number): Promise<void> {
  return new Promise(resolve => setTimeout(resolve, ms))
}

const WRITE_ATTEMPTS = 5

export async function writeWithRetry(
  characteristic: Pick<BluetoothRemoteGATTCharacteristic, 'writeValueWithResponse'>,
  part: Uint8Array<ArrayBuffer>,
  wait: (ms: number) => Promise<void> = sleep,
): Promise<void> {
  for (let attempt = 1; ; attempt++) {
    try {
      await characteristic.writeValueWithResponse(part)
      return
    } catch (error) {
      if (attempt >= WRITE_ATTEMPTS || (error as DOMException).name !== 'NotSupportedError' && (error as DOMException).name !== 'NetworkError') throw error
      console.info('slate.setup: Slate is busy, writing again', attempt)
      await wait(150 * attempt)
    }
  }
}

class BluetoothTransport implements Transport {
  readonly kind = 'bluetooth'
  onLine: (line: string) => void = () => {}
  onClose: (reason: string) => void = () => {}
  private buffer = new LineBuffer()
  private queue: Promise<void> = Promise.resolve()
  private closed = false
  readonly name: string
  private device: BluetoothDevice
  private command: BluetoothRemoteGATTCharacteristic
  private status: BluetoothRemoteGATTCharacteristic

  constructor(device: BluetoothDevice, command: BluetoothRemoteGATTCharacteristic, status: BluetoothRemoteGATTCharacteristic) {
    this.device = device
    this.command = command
    this.status = status
    this.name = device.name ?? 'Slate'
    status.addEventListener('characteristicvaluechanged', () => {
      const value = status.value
      if (!value) return
      for (const line of this.buffer.push(new Uint8Array(value.buffer, value.byteOffset, value.byteLength))) this.onLine(line)
    })
    device.addEventListener('gattserverdisconnected', () => this.ended('Bluetooth disconnected'))
  }

  send(line: string): Promise<void> {
    const parts = chunks(line, WRITE_CHUNK)
    const write = this.queue.then(async () => {
      for (const part of parts) await writeWithRetry(this.command, part)
    })
    this.queue = write.catch(() => {})
    return write
  }

  private ended(reason: string): void {
    if (this.closed) return
    this.closed = true
    this.onClose(reason)
  }

  async close(): Promise<void> {
    try {
      await this.status.stopNotifications()
    } catch {
      console.info('slate.setup: notifications already stopped')
    }
    this.device.gatt?.disconnect()
    this.ended('closed')
  }
}

export async function openBluetooth(onPairing: (name: string) => void): Promise<Transport> {
  const device = await navigator.bluetooth.requestDevice({
    filters: [{ services: [SERVICE] }, { namePrefix: 'Slate-' }],
    optionalServices: [SERVICE],
  })
  const server = await device.gatt!.connect()
  const service = await server.getPrimaryService(SERVICE)
  const [command, status] = await Promise.all([
    service.getCharacteristic(COMMAND),
    service.getCharacteristic(STATUS),
  ])
  onPairing(device.name ?? 'Slate')
  const started = Date.now()
  let delay = 100
  for (;;) {
    try {
      await status.startNotifications()
      break
    } catch (error) {
      if (!device.gatt?.connected) {
        if (Date.now() - started > PAIRING_MS) throw error
        await device.gatt!.connect()
      }
      if (Date.now() - started > PAIRING_MS) throw error
      console.info('slate.setup: waiting for pairing', error)
      await sleep(delay)
      delay = Math.min(500, Math.round(delay * 1.5))
    }
  }
  return new BluetoothTransport(device, command, status)
}

class SerialTransport implements Transport {
  readonly kind = 'serial'
  readonly name = 'Slate on USB'
  onLine: (line: string) => void = () => {}
  onClose: (reason: string) => void = () => {}
  private port: SerialPort
  private reader?: ReadableStreamDefaultReader<Uint8Array>
  private closed = false

  constructor(port: SerialPort) {
    this.port = port
    void this.read()
  }

  private async read(): Promise<void> {
    const buffer = new LineBuffer()
    try {
      while (this.port.readable && !this.closed) {
        this.reader = this.port.readable.getReader()
        for (;;) {
          const { value, done } = await this.reader.read()
          if (done) break
          for (const line of buffer.push(value)) {
            const at = line.indexOf(SERIAL_PREFIX)
            if (at >= 0) this.onLine(line.slice(at + SERIAL_PREFIX.length))
          }
        }
        this.reader.releaseLock()
      }
    } catch (error) {
      console.warn('slate.setup: serial read ended', error)
    }
    if (!this.closed) {
      this.closed = true
      this.onClose('USB disconnected')
    }
  }

  async send(line: string): Promise<void> {
    const writer = this.port.writable!.getWriter()
    try {
      for (const part of chunks(`!${line}`, 256)) await writer.write(part)
    } finally {
      writer.releaseLock()
    }
  }

  async close(): Promise<void> {
    this.closed = true
    try {
      await this.reader?.cancel()
      await this.port.close()
    } catch (error) {
      console.warn('slate.setup: serial close', error)
    }
    this.onClose('closed')
  }
}

export async function openSerial(): Promise<Transport> {
  const port = await navigator.serial.requestPort({
    filters: [{ usbVendorId: ESPRESSIF }, { usbVendorId: SILICON_LABS }, { usbVendorId: WCH }],
  })
  await port.open({ baudRate: 921600 })
  try {
    await port.setSignals({ dataTerminalReady: false, requestToSend: false })
  } catch (error) {
    console.info('slate.setup: serial signals unchanged', error)
  }
  return new SerialTransport(port)
}

export type BridgeEvent = { type: 'line'; line: string } | { type: 'passkey'; code: string } | { type: 'closed'; reason: string }

class BridgeTransport implements Transport {
  readonly kind = 'bridge'
  readonly name: string
  onLine: (line: string) => void = () => {}
  onClose: (reason: string) => void = () => {}
  private socket: WebSocket

  constructor(socket: WebSocket, name: string) {
    this.socket = socket
    this.name = name
    socket.addEventListener('message', ({ data }) => {
      const event = JSON.parse(String(data)) as BridgeEvent
      if (event.type === 'line') this.onLine(event.line)
      if (event.type === 'closed') {
        this.onClose(event.reason)
        socket.close()
      }
    })
    socket.addEventListener('close', () => this.onClose('Bridge closed'))
  }

  async send(line: string): Promise<void> {
    this.socket.send(JSON.stringify({ type: 'line', line }))
  }

  async close(): Promise<void> {
    this.socket.close()
  }
}

export async function openBridge(url: string, onPairing: (name: string, code: string) => void): Promise<Transport> {
  const socket = new WebSocket(url)
  return await new Promise<Transport>((resolve, reject) => {
    socket.addEventListener('error', () => reject(new Error('The simulator bridge is not running')))
    socket.addEventListener('message', function first({ data }) {
      const event = JSON.parse(String(data)) as BridgeEvent | { type: 'paired'; name: string }
      if (event.type === 'passkey') onPairing('Slate', event.code)
      if (event.type === 'paired') {
        socket.removeEventListener('message', first)
        resolve(new BridgeTransport(socket, event.name))
      }
    })
  })
}
