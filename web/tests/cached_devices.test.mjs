import assert from 'node:assert/strict'
import test from 'node:test'
import fc from 'fast-check'
import { forgetDevice, rememberDevice, withDevice } from '../src/cachedDevices.ts'
import { readCachedDevices, writeCachedDevices } from '../src/pwa.ts'

const items = new Map()
globalThis.localStorage = {
  getItem: key => items.get(key) ?? null,
  setItem: (key, value) => { items.set(key, String(value)) },
  removeItem: key => { items.delete(key) },
}

const slate = (id, name = `Slate-${id}`) => ({ id, name, hardware_id: 'a1b2c3d4e5f6', created_at: 1, linked_at: 1, last_seen_at: null, online: true })

test('removing a Slate drops it from the cached list Home paints first', () => {
  items.clear()
  writeCachedDevices([slate('a'), slate('b')])
  forgetDevice('a')
  assert.deepEqual(readCachedDevices().devices.map(device => device.id), ['b'])
  forgetDevice('b')
  assert.deepEqual(readCachedDevices().devices, [])
})

test('removing with nothing cached leaves nothing cached', () => {
  items.clear()
  forgetDevice('a')
  assert.equal(readCachedDevices(), null)
})

test('a newly added Slate joins the cached list, even the very first one', () => {
  items.clear()
  writeCachedDevices([])
  rememberDevice(slate('a'))
  assert.deepEqual(readCachedDevices().devices.map(device => device.id), ['a'])
  items.clear()
  rememberDevice(slate('b'))
  assert.deepEqual(readCachedDevices().devices.map(device => device.id), ['b'])
})

test('a renamed Slate keeps its place and takes its new name', () => {
  items.clear()
  writeCachedDevices([slate('a'), slate('b'), slate('c')])
  rememberDevice(slate('b', 'Kitchen'))
  assert.deepEqual(readCachedDevices().devices.map(device => device.name), ['Slate-a', 'Kitchen', 'Slate-c'])
})

test('withDevice always holds each Slate once and keeps the others in order', () => {
  fc.assert(fc.property(fc.uniqueArray(fc.string(), { maxLength: 6 }), fc.string(), (ids, id) => {
    const next = withDevice(ids.map(each => slate(each)), slate(id, 'New'))
    assert.equal(next.filter(device => device.id === id).length, 1)
    assert.equal(next.find(device => device.id === id).name, 'New')
    assert.deepEqual(next.filter(device => device.id !== id).map(device => device.id), ids.filter(each => each !== id))
  }))
})
