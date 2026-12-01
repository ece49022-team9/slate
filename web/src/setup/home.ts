export type Place = {
  city: string
  region: string
  country: string
  latitude: number
  longitude: number
  time_zone: string
}

export function cityLevel(value: number): number {
  return Math.round(value * 100) / 100 + 0
}

const NOT_PLACES = new Set(['UTC', 'GMT', 'Etc', 'Universal', 'Zulu'])

export function zoneCity(zone: string | undefined): string | null {
  if (!zone) return null
  const parts = zone.split('/')
  if (parts.length < 2 || NOT_PLACES.has(parts[0])) return null
  const city = parts[parts.length - 1].replace(/_/g, ' ').trim()
  return city && !/\d/.test(city) ? city : null
}

export function browserZone(): string | undefined {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone
  } catch {
    return undefined
  }
}

export function placeLabel(place: Place): string {
  const parts = [place.city]
  if (place.region && place.region !== place.city) parts.push(place.region)
  parts.push(place.country)
  return parts.join(', ')
}

export function localTime(zone: string, now: Date = new Date()): string {
  try {
    return new Intl.DateTimeFormat('en-US', { hour: 'numeric', minute: '2-digit', timeZone: zone, timeZoneName: 'short' }).format(now)
  } catch {
    return ''
  }
}

export function samePlace(a: Place | null | undefined, b: Place | null | undefined): boolean {
  return Boolean(a && b && placeLabel(a) === placeLabel(b) && a.latitude === b.latitude && a.longitude === b.longitude)
}

export function locationProblem(code: number | undefined): string {
  if (code === 1) return 'Location is off for this site. Type your city instead.'
  if (code === 3) return 'Finding your location took too long. Type your city instead.'
  return 'Couldn’t find your location. Type your city instead.'
}
