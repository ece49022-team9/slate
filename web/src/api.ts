export type Device = {
  id: string
  name: string
  hardware_id: string
  created_at: number
  linked_at: number
  last_seen_at: number | null
  online: boolean
}

export type Turn = { online: boolean; turn_id?: string; transcript?: string; reply?: string }

export type Eduroam = {
  found: boolean
  supported: boolean
  institution?: string
  ca_pem?: string
  server_domain?: string
  anonymous_identity?: string
}

export type Institution = { id: string; name: string; country: string }

export class ApiError extends Error {
  readonly status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const response = await fetch(`/api${path}`, {
    method,
    credentials: 'same-origin',
    headers: {
      ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
      ...(method === 'GET' ? {} : { 'X-Slate-Request': '1' }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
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
  signIn: (invite: string) => call<void>('POST', '/owner/session', { invite }),
  signOut: () => call<void>('DELETE', '/owner/session'),
  service: () => call<{ origin: string }>('GET', '/service'),
  devices: () => call<Device[]>('GET', '/devices'),
  device: (id: string) => call<Device>('GET', `/devices/${id}`),
  register: (verifier: string, hardwareId: string, name: string, replace = false) =>
    call<Device>('POST', '/devices', { verifier, hardware_id: hardwareId, name, replace }),
  rename: (id: string, name: string) => call<Device>('PATCH', `/devices/${id}`, { name }),
  forget: (id: string) => call<void>('DELETE', `/devices/${id}`),
  reopenSetup: (id: string) => call<{ state: string }>('POST', `/devices/${id}/setup`),
  turn: (id: string) => call<Turn>('GET', `/devices/${id}/turn`),
  eduroam: (realm: string) => call<Eduroam>('GET', `/wifi/eduroam?realm=${encodeURIComponent(realm)}`),
  institutions: (search: string) => call<{ institutions: Institution[] }>('GET', `/wifi/eduroam?search=${encodeURIComponent(search)}`),
  institution: (id: string) => call<Eduroam>('GET', `/wifi/eduroam?institution=${encodeURIComponent(id)}`),
}
