import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { test } from 'node:test'

const store = new Map()
globalThis.sessionStorage = { getItem: key => store.get(key) ?? null, setItem: (key, value) => store.set(key, value), removeItem: key => store.delete(key) }
const sockets = []
globalThis.WebSocket = class {
  constructor(url, protocols) { this.url = url; this.protocols = protocols; this.sent = []; this.listeners = {}; sockets.push(this) }
  addEventListener(kind, listener) { (this.listeners[kind] ??= []).push(listener) }
  send(data) { this.sent.push(JSON.parse(data)) }
  close() {}
  emit(kind, event = {}) { for (const listener of this.listeners[kind] ?? []) listener(event) }
}

const { DemoTransport, demoSlate } = await import('../src/setup/demo.ts')
const { SlateLink } = await import('../src/setup/link.ts')
const { decode } = await import('../src/setup/protocol.ts')
const home = new TextEncoder().encode('Home')

test('the whole setup conversation with the demo Slate', { timeout: 60_000 }, async () => {
  const link = new SlateLink(new DemoTransport())
  const hello = await link.hello()
  assert.equal(hello.name, demoSlate.name)
  assert.equal(hello.linked, false)
  const networks = await link.scan()
  assert.deepEqual(networks.map(network => network.name), ['Home', 'Sudarshan’s iPhone', 'eduroam', 'Cafe Guest', 'Far Away'])
  assert.equal(networks[2].security, 'enterprise')
  const linked = await link.link('https://slate.example')
  assert.equal(linked.verifier, createHash('sha256').update(demoSlate.token).digest('hex'))
  assert.equal(decode(demoSlate.token).length, 32)
  assert.equal(linked.hardwareId, demoSlate.hardwareId)

  const wrong = await link.join({ ssid: home, password: 'nope nope' }, () => {})
  assert.deepEqual(wrong, { ok: false, reason: 'wrong_password', detail: 'wrong_password' })
  const missing = await link.join({ ssid: new TextEncoder().encode('Nowhere'), password: 'whatever1' }, () => {})
  assert.equal(missing.reason, 'not_found')
  const rejected = await link.join({ ssid: new TextEncoder().encode('eduroam'), password: 'bad', identity: 'me@purdue.edu' }, () => {})
  assert.equal(rejected.reason, 'rejected')

  const steps = []
  const closed = new Promise(resolve => link.onClose(resolve))
  const joined = await link.join({ ssid: home, password: 'correct horse' }, step => steps.push(step))
  assert.deepEqual(joined, { ok: true, ip: '192.168.1.42', portal: false, internet: true })
  assert.deepEqual(steps, ['joining', 'joined', 'online'])
  await closed
  assert.equal(link.closed, true)
  await assert.rejects(link.hello(), /no longer connected/)
  const socket = sockets.at(-1)
  assert.equal(socket.url, 'wss://slate.example/api/device/socket')
  assert.deepEqual(socket.protocols, ['slate', demoSlate.token])
  socket.emit('open')
  assert.deepEqual(socket.sent, [{ type: 'hello', rate: 16000 }])
  socket.emit('message', { data: JSON.stringify({ type: 'revoked' }) })
  assert.equal(demoSlate.token, '')
})

test('saved networks, a portal, forget and erase', { timeout: 60_000 }, async () => {
  const link = new SlateLink(new DemoTransport())
  const cafe = await link.join({ ssid: new TextEncoder().encode('Cafe Guest'), password: '' }, () => {})
  assert.deepEqual(cafe, { ok: true, ip: '192.168.1.42', portal: true, internet: true })
  const saved = await link.networks()
  assert.ok(saved.some(network => network.name === 'Cafe Guest' && !network.enterprise))
  await link.forget(new TextEncoder().encode('Cafe Guest'))
  assert.ok(!(await link.networks()).some(network => network.name === 'Cafe Guest'))
  await link.certificate('-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n')
  await link.erase()
  assert.deepEqual(await link.networks(), [])
})
