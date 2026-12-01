import assert from 'node:assert/strict'
import test from 'node:test'
import fc from 'fast-check'
import { homeApi } from '../src/setup/homeApi.ts'
import { cityLevel, localTime, locationProblem, placeLabel, samePlace, zoneCity } from '../src/setup/home.ts'

const lafayette = {
  city: 'West Lafayette',
  region: 'Indiana',
  country: 'United States',
  latitude: 40.4259,
  longitude: -86.9081,
  time_zone: 'America/Indiana/Indianapolis',
}

test('the browser time zone suggests its own city', () => {
  assert.equal(zoneCity('America/Indiana/Indianapolis'), 'Indianapolis')
  assert.equal(zoneCity('America/Los_Angeles'), 'Los Angeles')
  assert.equal(zoneCity('America/Argentina/Buenos_Aires'), 'Buenos Aires')
  assert.equal(zoneCity('Asia/Kolkata'), 'Kolkata')
  for (const zone of ['UTC', 'Etc/GMT+5', 'Etc/UTC', '', undefined, 'GMT']) assert.equal(zoneCity(zone), null)
})

test('every zone the browser knows gives a plain city or nothing, and a clock', () => {
  for (const zone of Intl.supportedValuesOf('timeZone')) {
    const city = zoneCity(zone)
    if (city !== null) {
      assert.ok(city.length > 0, zone)
      assert.ok(!/[/_\d]/.test(city), `${zone} -> ${city}`)
    }
    assert.match(localTime(zone), /^\d{1,2}:\d{2}\s?(AM|PM) /, zone)
  }
})

test('local time is the time in that zone, not the browser’s', () => {
  const now = new Date(Date.UTC(2026, 11, 1, 18, 4))
  assert.match(localTime('America/Indiana/Indianapolis', now), /^1:04\s?PM EST$/)
  assert.match(localTime('America/Chicago', now), /^12:04\s?PM CST$/)
  assert.equal(localTime('Not/AZone', now), '')
})

test('labels say each part once and same-place compares what the user sees', () => {
  assert.equal(placeLabel(lafayette), 'West Lafayette, Indiana, United States')
  assert.equal(placeLabel({ ...lafayette, city: 'Singapore', region: 'Singapore', country: 'Singapore' }), 'Singapore, Singapore')
  assert.equal(placeLabel({ ...lafayette, region: '' }), 'West Lafayette, United States')
  assert.ok(samePlace(lafayette, { ...lafayette }))
  assert.ok(!samePlace(lafayette, { ...lafayette, latitude: 40.27 }))
  assert.ok(!samePlace(lafayette, null))
  fc.assert(fc.property(fc.string({ minLength: 1 }), fc.string(), fc.string({ minLength: 1 }), (city, region, country) => {
    const label = placeLabel({ ...lafayette, city, region, country })
    assert.ok(label.startsWith(city))
    assert.ok(label.endsWith(country))
  }))
})

test('location failures always point to typing a city', () => {
  for (const code of [undefined, 1, 2, 3]) assert.match(locationProblem(code), /Type your city instead\.$/)
})

test('browser coordinates leave the page only at city precision', () => {
  fc.assert(fc.property(fc.double({ min: -90, max: 90, noNaN: true }), latitude => {
    const kept = cityLevel(latitude)
    assert.ok(Math.abs(kept - latitude) <= 0.005 + 1e-9, `${latitude} -> ${kept}`)
    assert.ok(Object.is(kept, Math.round(kept * 100) / 100 + 0), `${kept}`)
    assert.ok(!Object.is(kept, -0))
  }))
})

test('the nearest town is asked for in a POST body, never in the address', async () => {
  const sent = []
  const real = globalThis.fetch
  globalThis.fetch = async (url, options) => {
    sent.push({ url, options })
    return new Response(JSON.stringify(lafayette), { status: 200, headers: { 'content-type': 'application/json' } })
  }
  try {
    const place = await homeApi.placeNear(40.425869, -86.908066)
    assert.equal(place.city, 'West Lafayette')
  } finally {
    globalThis.fetch = real
  }
  assert.equal(sent.length, 1)
  assert.equal(sent[0].url, '/api/places/near')
  assert.equal(sent[0].options.method, 'POST')
  assert.equal(sent[0].options.headers['X-Slate-Request'], '1')
  assert.deepEqual(JSON.parse(sent[0].options.body), { latitude: 40.43, longitude: -86.91 })
})
