import assert from 'node:assert/strict'
import test from 'node:test'
import fc from 'fast-check'
import { primaryWay } from '../src/setup/hints.ts'

test('Change Wi-Fi on a reachable Slate makes Open setup on Slate the only primary button', () => {
  assert.equal(primaryWay({ reopen: true, bridge: false, bluetooth: true, serial: true }), 'reopen')
  assert.equal(primaryWay({ reopen: false, bridge: false, bluetooth: true, serial: true }), 'bluetooth')
  assert.equal(primaryWay({ reopen: false, bridge: false, bluetooth: false, serial: true }), 'serial')
  assert.equal(primaryWay({ reopen: false, bridge: false, bluetooth: false, serial: false }), 'hotspot')
  assert.equal(primaryWay({ reopen: false, bridge: true, bluetooth: true, serial: false }), 'bridge')
})

test('exactly one shown button is primary whatever the browser can do', () => {
  fc.assert(fc.property(fc.boolean(), fc.boolean(), fc.boolean(), fc.boolean(), (reopen, bridge, bluetooth, serial) => {
    const shown = ['hotspot', ...(reopen ? ['reopen'] : []), ...(bridge ? ['bridge'] : []), ...(bluetooth ? ['bluetooth'] : []), ...(serial ? ['serial'] : [])]
    const primary = primaryWay({ reopen, bridge, bluetooth, serial })
    assert.equal(shown.filter(way => way === primary).length, 1)
  }))
})
