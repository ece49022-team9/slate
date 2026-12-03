export type Security = 'open' | 'wep' | 'wpa' | 'wpa2' | 'wpa3' | 'wpa2-wpa3' | 'enterprise' | 'other'
export type JoinFailure = 'wrong_password' | 'not_found' | 'rejected' | 'weak_signal' | 'no_address' | 'timeout'
export type Network = { ssid: Uint8Array; name: string; rssi: number; security: Security; channel: number }
export type SavedNetwork = { ssid: Uint8Array; name: string; enterprise: boolean }
export type Hello = { name: string; mac: string; linked: boolean; online: boolean; ssid: Uint8Array | null }

export type Reply =
  | { kind: 'hello'; hello: Hello }
  | { kind: 'net'; network: Network }
  | { kind: 'scan-end'; count: number }
  | { kind: 'linked'; verifier: string; hardwareId: string }
  | { kind: 'joining' }
  | { kind: 'joined'; ip: string }
  | { kind: 'online' }
  | { kind: 'saved'; network: SavedNetwork }
  | { kind: 'networks-end'; count: number }
  | { kind: 'forgot'; ssid: Uint8Array }
  | { kind: 'done' }
  | { kind: 'erased' }
  | { kind: 'error'; code: string; detail: string[] }
  | { kind: 'other'; line: string }

const securities: readonly Security[] = ['open', 'wep', 'wpa', 'wpa2', 'wpa3', 'wpa2-wpa3', 'enterprise', 'other']
export const LINE_MAX = 767

export function encode(value: string | Uint8Array): string {
  const bytes = typeof value === 'string' ? new TextEncoder().encode(value) : value
  let binary = ''
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '')
}

export function decode(text: string): Uint8Array {
  if (!/^[A-Za-z0-9_-]*$/.test(text) || text.length % 4 === 1) throw new Error(`Not base64url: ${text}`)
  const padded = text.replaceAll('-', '+').replaceAll('_', '/') + '='.repeat((4 - text.length % 4) % 4)
  const bytes = Uint8Array.from(atob(padded), character => character.charCodeAt(0))
  if (encode(bytes) !== text) throw new Error(`Not canonical base64url: ${text}`)
  return bytes
}

export function networkName(ssid: Uint8Array): string {
  return new TextDecoder('utf-8', { fatal: false }).decode(ssid)
}

export function sameBytes(left: Uint8Array, right: Uint8Array): boolean {
  return left.length === right.length && left.every((byte, index) => byte === right[index])
}

export function bars(rssi: number): 0 | 1 | 2 | 3 | 4 {
  if (rssi >= -55) return 4
  if (rssi >= -65) return 3
  if (rssi >= -75) return 2
  if (rssi >= -85) return 1
  return 0
}

export type JoinRequest = {
  ssid: Uint8Array
  password: string
  identity?: string
  anonymousIdentity?: string
  serverDomain?: string
}

export const command = {
  hello: () => 'hello',
  scan: () => 'scan',
  link: (origin: string) => {
    const url = new URL(origin)
    if ((url.protocol !== 'https:' && url.protocol !== 'http:') || url.pathname !== '/' || url.search || url.hash) {
      throw new Error(`Slate links to a service origin such as https://slate.example, not ${origin}`)
    }
    return `link ${url.origin}`
  },
  join: (request: JoinRequest) => {
    const fields = [encode(request.ssid), encode(request.password)]
    if (request.identity) {
      fields.push(encode(request.identity))
      if (request.anonymousIdentity || request.serverDomain) fields.push(encode(request.anonymousIdentity ?? ''))
      if (request.serverDomain) fields.push(encode(request.serverDomain))
    }
    return `join ${fields.join(' ')}`
  },
  networks: () => 'networks',
  forget: (ssid: Uint8Array) => `forget ${encode(ssid)}`,
  finish: () => 'finish',
  erase: () => 'erase',
  caClear: () => 'net ca clear',
  caAdd: (line: string) => `net ca add ${line}`,
}

export function caLines(pem: string): string[] {
  return pem.split(/\r?\n/).map(line => line.trim()).filter(Boolean)
}

function keyValues(words: string[]): Map<string, string> {
  const pairs = new Map<string, string>()
  for (const word of words) {
    const at = word.indexOf('=')
    if (at > 0) pairs.set(word.slice(0, at), word.slice(at + 1))
  }
  return pairs
}

function count(word: string | undefined): number {
  const value = Number(word)
  return Number.isInteger(value) && value >= 0 ? value : 0
}

export function parse(line: string): Reply {
  const words = line.trim().split(/ +/)
  const [head, ...rest] = words
  try {
    if (head === 'hello') {
      const pairs = keyValues(rest)
      const ssid = pairs.get('ssid')
      return {
        kind: 'hello',
        hello: {
          name: pairs.get('name') ?? 'Slate',
          mac: pairs.get('mac') ?? '',
          linked: pairs.get('linked') === '1',
          online: pairs.get('net') === 'up',
          ssid: ssid ? decode(ssid) : null,
        },
      }
    }
    if (head === 'net' && rest.length === 4 && /^-?\d+$/.test(rest[0]) && /^\d+$/.test(rest[2])) {
      const security = securities.includes(rest[1] as Security) ? rest[1] as Security : 'other'
      const ssid = decode(rest[3])
      return { kind: 'net', network: { ssid, name: networkName(ssid), rssi: Number(rest[0]), security, channel: Number(rest[2]) } }
    }
    if (head === 'scan' && rest[0] === 'end') return { kind: 'scan-end', count: count(rest[1]) }
    if (head === 'linked' && /^[0-9a-f]{64}$/.test(rest[0] ?? '') && /^[0-9a-f]{12}$/.test(rest[1] ?? '')) {
      return { kind: 'linked', verifier: rest[0], hardwareId: rest[1] }
    }
    if (head === 'joining' && rest.length === 0) return { kind: 'joining' }
    if (head === 'joined') return { kind: 'joined', ip: rest[0] ?? '' }
    if (head === 'online' && rest.length === 0) return { kind: 'online' }
    if (head === 'saved' && rest.length === 2 && (rest[1] === 'personal' || rest[1] === 'enterprise')) {
      const ssid = decode(rest[0])
      return { kind: 'saved', network: { ssid, name: networkName(ssid), enterprise: rest[1] === 'enterprise' } }
    }
    if (head === 'networks' && rest[0] === 'end') return { kind: 'networks-end', count: count(rest[1]) }
    if (head === 'forgot' && rest.length === 1) return { kind: 'forgot', ssid: decode(rest[0]) }
    if (head === 'done' && rest.length === 0) return { kind: 'done' }
    if (head === 'erased' && rest.length === 0) return { kind: 'erased' }
    if (head === 'error') return { kind: 'error', code: rest[0] ?? 'unknown', detail: rest.slice(1) }
  } catch {
    return { kind: 'other', line }
  }
  return { kind: 'other', line }
}

export class LineBuffer {
  private pending: number[] = []
  private overflow = false
  private decoder = new TextDecoder('utf-8', { fatal: false })

  push(chunk: Uint8Array): string[] {
    const lines: string[] = []
    for (const byte of chunk) {
      if (byte === 0x0a) {
        if (!this.overflow) {
          const line = this.decoder.decode(Uint8Array.from(this.pending)).replace(/\r$/, '')
          if (line && !line.includes('\0')) lines.push(line)
        }
        this.pending = []
        this.overflow = false
      } else if (this.pending.length < LINE_MAX) {
        this.pending.push(byte)
      } else {
        this.overflow = true
      }
    }
    return lines
  }
}

export function chunks(line: string, size: number): Uint8Array<ArrayBuffer>[] {
  const bytes = new TextEncoder().encode(`${line}\n`)
  if (bytes.length > LINE_MAX + 1) throw new Error(`A setup line is over ${LINE_MAX} bytes`)
  const parts: Uint8Array<ArrayBuffer>[] = []
  for (let offset = 0; offset < bytes.length; offset += size) parts.push(bytes.slice(offset, offset + size))
  return parts
}

export const failureText: Record<JoinFailure, string> = {
  wrong_password: 'The password didn’t work.',
  not_found: 'Slate can’t see that network.',
  rejected: 'The network turned down that username and password.',
  weak_signal: 'The signal is too weak where Slate is.',
  no_address: 'Slate joined, but the network never gave it an address.',
  timeout: 'Slate couldn’t finish joining in time.',
}

export function failure(detail: string[]): JoinFailure {
  const reason = detail[0] as JoinFailure
  return reason in failureText ? reason : 'timeout'
}
