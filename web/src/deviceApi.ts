import {
  call,
  type Claim,
  type ClaimStatus,
  type Device,
  type Eduroam,
  type Institution,
  type Turn,
} from './api.ts'

export const api = {
  service: () => call<{ origin: string }>('GET', '/service'),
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
  institutions: (search: string) =>
    call<{ institutions: Institution[] }>('GET', `/wifi/eduroam?search=${encodeURIComponent(search)}`),
  institution: (id: string) => call<Eduroam>('GET', `/wifi/eduroam?institution=${encodeURIComponent(id)}`),
}
