import { decode, encode, networkName, sameBytes, type Security } from './protocol.ts'
import type { Transport } from './transports.ts'

type DemoNetwork = { name: string; security: Security; rssi: number; channel: number; password?: string; portal?: boolean; identityPassword?: string }

export const DEMO_NETWORKS: DemoNetwork[] = [
  { name: 'Home', security: 'wpa2', rssi: -48, channel: 6, password: 'correct horse' },
  { name: 'Sudarshan’s iPhone', security: 'wpa2', rssi: -55, channel: 1, password: 'correct horse' },
  { name: 'eduroam', security: 'enterprise', rssi: -60, channel: 11, identityPassword: 'purdue' },
  { name: 'Cafe Guest', security: 'open', rssi: -70, channel: 1, portal: true },
  { name: 'Far Away', security: 'wpa2', rssi: -88, channel: 11, password: 'correct horse' },
]

function sleep(ms: number): Promise<void> {
  return new Promise(resolve => setTimeout(resolve, ms))
}

async function sha256(text: string): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text))
  return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, '0')).join('')
}

function hardwareId(): string {
  const saved = sessionStorage.getItem('slate.demo.hardware')
  if (saved) return saved
  const fresh = 'a4cf12' + [...crypto.getRandomValues(new Uint8Array(3))].map(byte => byte.toString(16).padStart(2, '0')).join('')
  sessionStorage.setItem('slate.demo.hardware', fresh)
  return fresh
}

export class DemoSlate {
  readonly hardwareId = hardwareId()
  readonly name = `Slate-${this.hardwareId.slice(-4).toUpperCase()}`
  token = sessionStorage.getItem('slate.demo.token') ?? ''
  origin = sessionStorage.getItem('slate.demo.origin') ?? ''
  saved: { ssid: Uint8Array; enterprise: boolean }[] = []
  current: Uint8Array | null = null
  socket?: WebSocket
  onRemote: (event: 'setup' | 'revoked' | 'online' | 'offline') => void = () => {}

  socketUrl(): string {
    const url = new URL(this.origin)
    return `${url.protocol === 'https:' ? 'wss' : 'ws'}://${url.host}/api/device/socket`
  }

  goOnline(): void {
    if (!this.token || !this.origin) return
    this.socket?.close()
    const socket = this.socket = new WebSocket(this.socketUrl(), ['slate', this.token])
    socket.addEventListener('open', () => {
      socket.send(JSON.stringify({ type: 'hello', rate: 16000 }))
      this.onRemote('online')
    })
    socket.addEventListener('message', ({ data }) => {
      if (typeof data !== 'string') return
      const event = JSON.parse(data) as { type?: string }
      if (event.type === 'setup') this.onRemote('setup')
      if (event.type === 'revoked') {
        this.token = ''
        sessionStorage.removeItem('slate.demo.token')
        this.onRemote('revoked')
      }
    })
    socket.addEventListener('close', () => {
      if (this.socket === socket) this.onRemote('offline')
    })
  }

  goOffline(): void {
    const socket = this.socket
    this.socket = undefined
    socket?.close()
  }

  async mintForClaim(origin: string): Promise<{ verifier: string; hardwareId: string; name: string }> {
    const bytes = crypto.getRandomValues(new Uint8Array(32))
    this.token = encode(bytes)
    this.origin = origin
    sessionStorage.setItem('slate.demo.token', this.token)
    sessionStorage.setItem('slate.demo.origin', this.origin)
    return { verifier: await sha256(this.token), hardwareId: this.hardwareId, name: this.name }
  }
}

export const demoSlate = new DemoSlate()

export class DemoTransport implements Transport {
  readonly kind = 'demo'
  readonly name = demoSlate.name
  onLine: (line: string) => void = () => {}
  onClose: (reason: string) => void = () => {}
  private closed = false
  private ca = 0
  private slate = demoSlate

  private say(line: string): void {
    if (!this.closed) this.onLine(line)
  }

  async send(line: string): Promise<void> {
    void this.handle(line.trim().split(' '))
  }

  private async handle([head, ...rest]: string[]): Promise<void> {
    const slate = this.slate
    if (head === 'hello') {
      await sleep(150)
      const ssid = slate.current ? encode(slate.current) : ''
      this.say(`hello v=2 name=${slate.name} mac=${slate.hardwareId.match(/../g)!.join(':')} linked=${slate.token ? 1 : 0} net=${slate.current ? 'up' : 'down'} ssid=${ssid}`)
    } else if (head === 'scan') {
      await sleep(1400)
      for (const network of DEMO_NETWORKS) this.say(`net ${network.rssi} ${network.security} ${network.channel} ${encode(network.name)}`)
      this.say(`scan end ${DEMO_NETWORKS.length}`)
    } else if (head === 'link') {
      await sleep(250)
      const bytes = crypto.getRandomValues(new Uint8Array(32))
      slate.token = encode(bytes)
      slate.origin = rest[0]
      sessionStorage.setItem('slate.demo.token', slate.token)
      sessionStorage.setItem('slate.demo.origin', slate.origin)
      this.say(`linked ${await sha256(slate.token)} ${slate.hardwareId}`)
    } else if (head === 'net' && rest[0] === 'ca') {
      if (rest[1] === 'clear') {
        this.ca = 0
        this.say('ca cleared')
      } else {
        this.ca += rest.slice(2).join(' ').length + 1
        this.say(`ca staged ${this.ca}`)
      }
    } else if (head === 'join') {
      await this.join(rest)
    } else if (head === 'networks') {
      for (const network of slate.saved) this.say(`saved ${encode(network.ssid)} ${network.enterprise ? 'enterprise' : 'personal'}`)
      this.say(`networks end ${slate.saved.length}`)
    } else if (head === 'forget') {
      const ssid = decode(rest[0])
      const before = slate.saved.length
      slate.saved = slate.saved.filter(network => !sameBytes(network.ssid, ssid))
      this.say(slate.saved.length < before ? `forgot ${rest[0]}` : 'error forget')
    } else if (head === 'finish') {
      await this.finish()
    } else if (head === 'erase') {
      slate.saved = []
      slate.current = null
      slate.token = ''
      sessionStorage.removeItem('slate.demo.token')
      slate.goOffline()
      this.say('erased')
    } else {
      this.say('error command')
    }
  }

  private async join(fields: string[]): Promise<void> {
    const slate = this.slate
    let ssid: Uint8Array, password: string, identity: string
    try {
      ssid = decode(fields[0])
      password = new TextDecoder().decode(decode(fields[1] ?? ''))
      identity = fields[2] ? new TextDecoder().decode(decode(fields[2])) : ''
    } catch {
      this.say('error wifi bad field')
      return
    }
    this.say('joining')
    const network = DEMO_NETWORKS.find(entry => entry.name === networkName(ssid))
    if (!network) {
      await sleep(4000)
      this.say('error join not_found')
      return
    }
    await sleep(1800)
    if (network.rssi < -85) {
      this.say('error join weak_signal')
      return
    }
    if (network.security === 'enterprise') {
      if (!identity || password !== network.identityPassword) {
        this.say('error join rejected')
        return
      }
    } else if (network.password && password !== network.password) {
      this.say('error join wrong_password')
      return
    }
    slate.current = ssid
    slate.saved = [{ ssid, enterprise: !!identity }, ...slate.saved.filter(entry => !sameBytes(entry.ssid, ssid))].slice(0, 4)
    this.say('joined 192.168.1.42')
    await sleep(700)
    if (network.portal) {
      this.say('error portal')
      return
    }
    this.say('online')
    if (slate.token) await this.finish()
  }

  private async finish(): Promise<void> {
    await sleep(400)
    this.say('done')
    await sleep(200)
    this.closed = true
    this.onClose('Slate finished setup and turned Bluetooth off')
    if (this.slate.current) this.slate.goOnline()
  }

  async close(): Promise<void> {
    if (this.closed) return
    this.closed = true
    this.onClose('closed')
  }
}
