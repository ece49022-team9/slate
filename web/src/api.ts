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

function notifyNetwork(ok: boolean): void {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent<boolean>('slate-network', { detail: ok }))
  }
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
    notifyNetwork(false)
    throw new NetworkError((failure as Error).message || 'Network unavailable')
  }
  notifyNetwork(true)
  if (response.status === 401 && path !== '/owner/session') window.dispatchEvent(new Event('slate-signed-out'))
  if (!response.ok) {
    let message = response.statusText
    try {
      const detail = (await response.json()).detail
      if (typeof detail === 'string') message = detail
    } catch {
      console.warn('slate.api: error without a JSON body', method, path, response.status)
    }
    throw new ApiError(response.status, message)
  }
  if (response.status === 204) return undefined as T
  return await response.json() as T
}

export const api = {
  owner: () => call<{ signed_in: boolean }>('GET', '/owner'),
  bootstrap: () => call<Bootstrap>('GET', '/bootstrap'),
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
