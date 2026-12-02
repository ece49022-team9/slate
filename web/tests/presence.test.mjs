import assert from 'node:assert/strict'
import test from 'node:test'
import fc from 'fast-check'
import { present, seen } from '../src/seen.ts'

const slate = { id: 'd1', name: 'Kitchen', hardware_id: 'a1b2c3d4e5f6', created_at: 1, linked_at: 1, last_seen_at: 1_000, online: true }

test('a Slate that just went offline reads as seen just now, not when it connected', () => {
  const now = Date.now() / 1000
  const dropped = present({ ...slate, last_seen_at: now - 5 * 3600 }, { device_id: 'd1', online: false }, now)
  assert.equal(dropped.online, false)
  assert.equal(dropped.last_seen_at, now)
  assert.equal(seen(dropped), 'Offline, seen just now')
})

test('a Slate coming online is stamped too and reads online', () => {
  const back = present({ ...slate, online: false }, { device_id: 'd1', online: true }, 2_000)
  assert.deepEqual([back.online, back.last_seen_at, seen(back)], [true, 2_000, 'Online'])
})

test('presence events for another Slate leave this one exactly as it was', () => {
  fc.assert(fc.property(fc.string(), fc.boolean(), fc.double({ noNaN: true }), (id, online, now) => {
    fc.pre(id !== slate.id)
    assert.equal(present(slate, { device_id: id, online }, now), slate)
  }))
})
