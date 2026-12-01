import {
  bootstrap,
  call,
  listDevices,
  signIn,
  type Claim,
  type ClaimStatus,
  type Device,
  type Eduroam,
  type Institution,
  type Place,
  type Turn,
} from './api.ts'

export const api = {
  owner: () => call<{ signed_in: boolean }>('GET', '/owner'),
  bootstrap,
  signIn,
  signOut: () => call<void>('DELETE', '/owner/session'),
  service: () => call<{ origin: string }>('GET', '/service'),
  devices: listDevices,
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
  places: (query: string) => call<{ places: Place[] }>('GET', `/places?q=${encodeURIComponent(query)}`),
  placeNear: (latitude: number, longitude: number) =>
    call<Place>('GET', `/places/near?latitude=${latitude.toFixed(4)}&longitude=${longitude.toFixed(4)}`),
  setHome: (id: string, place: Place) =>
    call<Device>('PUT', `/devices/${id}/home`, {
      city: place.city,
      region: place.region,
      country: place.country,
      latitude: place.latitude,
      longitude: place.longitude,
    }),
  institution: (id: string) => call<Eduroam>('GET', `/wifi/eduroam?institution=${encodeURIComponent(id)}`),
}
