import assert from 'node:assert/strict'
import test from 'node:test'
import fc from 'fast-check'
import { primaryWay, scanIntro, serverNameProblem } from '../src/setup/hints.ts'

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

test('the Wi-Fi intro never claims networks were found while Slate is still scanning', () => {
  assert.equal(scanIntro('Slate-334A', undefined, true), 'Slate-334A is looking for networks nearby…')
  assert.equal(scanIntro('Slate-334A', 0, true), 'Slate-334A is looking for networks nearby…')
  assert.equal(scanIntro('Slate-334A', 3, false), 'Slate-334A found these networks.')
  assert.equal(scanIntro('Slate-334A', 0, false), 'Slate-334A didn’t find any networks.')
  assert.equal(scanIntro('Slate-334A', undefined, false), '')
  fc.assert(fc.property(fc.string(), fc.option(fc.nat(), { nil: undefined }), (name, found) => {
    assert.doesNotMatch(scanIntro(name, found, true), /found these/)
  }))
})

test('a server name without a CA certificate is called out instead of silently dropped', () => {
  assert.match(serverNameProblem('radius.purdue.edu', ''), /CA certificate/)
  assert.equal(serverNameProblem('radius.purdue.edu', '-----BEGIN CERTIFICATE-----'), '')
  assert.equal(serverNameProblem('   ', ''), '')
  assert.equal(serverNameProblem('', ''), '')
})
