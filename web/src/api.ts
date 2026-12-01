import type { Place } from './setup/home.ts'

export type { Place }

export type Device = {
  id: string
  name: string
  hardware_id: string
  created_at: number
  linked_at: number
  last_seen_at: number | null
  online: boolean
  home?: Place | null
}

export type SoundSettings = { online: boolean; supported: boolean; volume?: number | null; muted?: boolean | null }

export type Turn = { online: boolean; turn_id?: string; transcript?: string; reply?: string }

export type Claim = {
  id: string
  code: string
  origin: string
  bundle: string
  expires_at: number
}

export type ClaimStatus = {
  id: string
  status: 'pending' | 'needs_replace' | 'claimed' | 'expired' | 'cancelled'
  expires_at: number
  hardware_id?: string
  name?: string
  device?: Device
}

export type Eduroam = {
  found: boolean
  supported: boolean
  institution?: string
  ca_pem?: string
  server_domain?: string
  anonymous_identity?: string
}

export type Institution = { id: string; name: string; country: string }

export type Bootstrap = {
  signed_in: boolean
  origin?: string
  devices?: Device[]
}

export class ApiError extends Error {
  readonly status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export class NetworkError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'NetworkError'
  }
}

export class ServiceUnreachable extends NetworkError {
  readonly status: number
  constructor(status: number, message: string) {
    super(message)
    this.name = 'ServiceUnreachable'
    this.status = status
  }
}

function notifyNetwork(ok: boolean): void {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent<boolean>('slate-network', { detail: ok }))
  }
}

function browserOnline(): boolean {
  return typeof navigator === 'undefined' || navigator.onLine !== false
}

export function lostConnection(failure: unknown): NetworkError {
  if (failure instanceof NetworkError) return failure
  if (browserOnline()) notifyNetwork(false)
  return new NetworkError((failure as Error)?.message || 'Network unavailable')
}

function fromService(body: unknown): body is { detail: unknown } {
  return typeof body === 'object' && body !== null && !Array.isArray(body) && 'detail' in body
}

async function readJson(response: Response): Promise<{ ok: true; value: unknown } | { ok: false }> {
  try {
    return { ok: true, value: await response.json() }
  } catch {
    return { ok: false }
  }
}

function unreachable(method: string, path: string, response: Response, why: string): ServiceUnreachable {
  console.warn('slate.api: reply did not come from the Slate service', method, path, response.status, why)
  notifyNetwork(false)
  return new ServiceUnreachable(response.status, `Slate service unavailable (${response.status})`)
}

export async function interpret<T>(method: string, path: string, response: Response): Promise<T> {
  if (response.ok) {
    if (response.status === 204) {
      notifyNetwork(true)
      return undefined as T
    }
    const body = await readJson(response)
    if (!body.ok) throw unreachable(method, path, response, 'success without a JSON body')
    notifyNetwork(true)
    return body.value as T
  }
  const body = await readJson(response)
  if (!body.ok || !fromService(body.value)) throw unreachable(method, path, response, 'error without the service error shape')
  notifyNetwork(true)
  if (response.status === 401 && path !== '/owner/session' && typeof window !== 'undefined') window.dispatchEvent(new Event('slate-signed-out'))
  const detail = body.value.detail
  throw new ApiError(response.status, typeof detail === 'string' ? detail : response.statusText)
}

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  let response: Response
  try {
    response = await fetch(`/api${path}`, {
      method,
      credentials: 'same-origin',
      headers: {
        ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        ...(method === 'GET' ? {} : { 'X-Slate-Request': '1' }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
  } catch (failure) {
    throw lostConnection(failure)
  }
  return await interpret<T>(method, path, response)
}

export function checkBootstrap(boot: unknown): Bootstrap {
  if (typeof boot !== 'object' || boot === null || typeof (boot as Bootstrap).signed_in !== 'boolean') {
    console.warn('slate.api: bootstrap reply has no signed_in flag')
    notifyNetwork(false)
    throw new ServiceUnreachable(200, 'Slate service sent an unexpected reply')
  }
  return boot as Bootstrap
}

export async function bootstrapFrom(pending: Promise<Response | Error>): Promise<Bootstrap> {
  const settled = await pending
  if (!(settled instanceof Response)) throw lostConnection(settled)
  return checkBootstrap(await interpret<unknown>('GET', '/bootstrap', settled))
}

export const api = {
  owner: () => call<{ signed_in: boolean }>('GET', '/owner'),
  bootstrap: async () => checkBootstrap(await call<unknown>('GET', '/bootstrap')),
  signIn: (invite: string) => call<void>('POST', '/owner/session', { invite }),
  signOut: () => call<void>('DELETE', '/owner/session'),
  service: () => call<{ origin: string }>('GET', '/service'),
  devices: () => call<Device[]>('GET', '/devices'),
  device: (id: string) => call<Device>('GET', `/devices/${id}`),
  register: (verifier: string, hardwareId: string, name: string, replace = false) =>
    call<Device>('POST', '/devices', { verifier, hardware_id: hardwareId, name, replace }),
  createClaim: () => call<Claim>('POST', '/devices/claims'),
  claim: (id: string) => call<ClaimStatus>('GET', `/devices/claims/${id}`),
  confirmClaim: (id: string) => call<Device>('POST', `/devices/claims/${id}/confirm`),
  cancelClaim: (id: string) => call<void>('DELETE', `/devices/claims/${id}`),
  redeemClaim: (code: string, verifier: string, hardwareId: string, name: string) =>
    call<{ status: 'claimed' | 'needs_replace'; device_id?: string }>('POST', '/devices/claim', {
      code,
      verifier,
      hardware_id: hardwareId,
      name,
    }),
  rename: (id: string, name: string) => call<Device>('PATCH', `/devices/${id}`, { name }),
  forget: (id: string) => call<void>('DELETE', `/devices/${id}`),
  reopenSetup: (id: string) => call<{ state: string }>('POST', `/devices/${id}/setup`),
  turn: (id: string) => call<Turn>('GET', `/devices/${id}/turn`),
  settings: (id: string) => call<SoundSettings>('GET', `/devices/${id}/settings`),
  changeSettings: (id: string, change: { volume?: number; mute?: true }) =>
    call<SoundSettings>('POST', `/devices/${id}/settings`, change),
  eduroam: (realm: string) => call<Eduroam>('GET', `/wifi/eduroam?realm=${encodeURIComponent(realm)}`),
  institutions: (search: string) => call<{ institutions: Institution[] }>('GET', `/wifi/eduroam?search=${encodeURIComponent(search)}`),
  places: (query: string) => call<{ places: Place[] }>('GET', `/places?q=${encodeURIComponent(query)}`),
  placeNear: (latitude: number, longitude: number) =>
    call<Place>('GET', `/places/near?latitude=${latitude.toFixed(4)}&longitude=${longitude.toFixed(4)}`),
  setHome: (id: string, place: Place) => call<Device>('PUT', `/devices/${id}/home`, {
    city: place.city,
    region: place.region,
    country: place.country,
    latitude: place.latitude,
    longitude: place.longitude,
  }),
  institution: (id: string) => call<Eduroam>('GET', `/wifi/eduroam?institution=${encodeURIComponent(id)}`),
}
