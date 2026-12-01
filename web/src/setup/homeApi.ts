import { call, type Device } from '../api.ts'
import { cityLevel, type Place } from './home.ts'

export const homeApi = {
  places: (query: string) => call<{ places: Place[] }>('GET', `/places?q=${encodeURIComponent(query)}`),
  placeNear: (latitude: number, longitude: number) =>
    call<Place>('POST', '/places/near', { latitude: cityLevel(latitude), longitude: cityLevel(longitude) }),
  setHome: (id: string, place: Place) => call<Device>('PUT', `/devices/${id}/home`, {
    city: place.city,
    region: place.region,
    country: place.country,
    latitude: place.latitude,
    longitude: place.longitude,
  }),
}
