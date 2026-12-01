import assert from 'node:assert/strict'
import { test } from 'node:test'
import fc from 'fast-check'
import { EventStream, RETRY_FIRST_MS, RETRY_LONGEST_MS, SILENT_MS } from '../src/events.ts'

function world({ seed = 0.5 } = {}) {
  const sockets = []
  const timers = new Map()
  const handlers = new Map()
  let now = 0
  let nextTimer = 1
  const state = { visible: true, online: true, hasSocket: true }
  const environment = {
    connect: url => {
      if (!state.hasSocket) return null
      const socket = {
        url,
        closedWith: undefined,
        onopen: null,
        onmessage: null,
        onclose: null,
        onerror: null,
        close(code) { this.closedWith = code },
      }
      sockets.push(socket)
      return socket
    },
    url: () => 'wss://slate.test/api/events',
    visible: () => state.visible,
    online: () => state.online,
    setTimer: (run, ms) => {
      const id = nextTimer++
      timers.set(id, { at: now + ms, ms, run })
      return id
    },
    clearTimer: id => { timers.delete(id) },
    random: () => seed,
    listen: (target, name, handler) => { handlers.set(`${target}:${name}`, handler) },
  }
  const advance = ms => {
    const until = now + ms
    for (;;) {
      let due = null
      for (const [id, timer] of timers) if (timer.at <= until && (!due || timer.at < due[1].at)) due = [id, timer]
      if (!due) break
      timers.delete(due[0])
      now = due[1].at
      due[1].run()
    }
    now = until
  }
  const live = () => sockets.filter(socket => socket.onmessage !== null)
  const current = () => {
    const found = live()
    assert.ok(found.length <= 1, 'more than one live socket')
    return found[0] ?? null
  }
  const fire = (name, event) => handlers.get(name)?.(event)
  return { environment, sockets, timers, state, advance, live, current, fire, now: () => now }
}

const send = (socket, value) => socket.onmessage({ data: typeof value === 'string' ? value : JSON.stringify(value) })

test('it opens one socket to the events path and emits reconnect once it opens', () => {
  const w = world()
  const stream = new EventStream(w.environment)
  const seen = []
  stream.subscribe(event => seen.push(event))
  stream.subscribe(() => {})
  assert.equal(w.sockets.length, 1)
  assert.equal(w.sockets[0].url, 'wss://slate.test/api/events')
  assert.equal(stream.connected, false)
  w.sockets[0].onopen()
  assert.equal(stream.connected, true)
  assert.deepEqual(seen, [{ type: 'reconnect' }])
})

test('events arrive in order, pings and junk are ignored, and nothing is emitted twice', () => {
  const w = world()
  const stream = new EventStream(w.environment)
  const seen = []
  stream.subscribe(event => seen.push(event))
  const socket = w.current()
  socket.onopen()
  send(socket, { type: 'devices' })
  send(socket, { type: 'ping' })
  send(socket, 'not json')
  send(socket, { type: 'device', device_id: 'a', online: true })
  send(socket, { type: 'device', device_id: 'a', online: false })
  assert.deepEqual(seen, [
    { type: 'reconnect' },
    { type: 'devices' },
    { type: 'device', device_id: 'a', online: true },
    { type: 'device', device_id: 'a', online: false },
  ])
})

test('a dropped connection retries with a growing, capped wait and emits reconnect again', () => {
  const w = world({ seed: 1 })
  const stream = new EventStream(w.environment)
  const seen = []
  stream.subscribe(event => seen.push(event.type))
  const waits = []
  for (let attempt = 0; attempt < 8; attempt++) {
    w.current().onclose()
    assert.equal(stream.connected, false)
    assert.equal(w.current(), null)
    const [timer] = w.timers.values()
    waits.push(timer.ms)
    w.advance(timer.ms)
    assert.equal(w.sockets.length, attempt + 2)
  }
  assert.deepEqual(waits, [1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000])
  w.current().onopen()
  send(w.current(), { type: 'ping' })
  assert.deepEqual(seen, ['reconnect'])
  w.current().onclose()
  const [timer] = w.timers.values()
  assert.equal(timer.ms, RETRY_FIRST_MS)
  w.advance(timer.ms)
  w.current().onopen()
  assert.deepEqual(seen, ['reconnect', 'reconnect'])
})

test('a server that accepts and closes before saying anything still backs off', () => {
  const w = world({ seed: 1 })
  const stream = new EventStream(w.environment)
  stream.subscribe(() => {})
  const waits = []
  for (let attempt = 0; attempt < 6; attempt++) {
    w.current().onopen()
    w.current().onclose()
    const [timer] = [...w.timers.values()].filter(item => item.ms !== SILENT_MS)
    waits.push(timer.ms)
    w.advance(timer.ms)
  }
  assert.deepEqual(waits, [1000, 2000, 4000, 8000, 16000, 30000])
})

test('a stream that goes silent for a minute is replaced', () => {
  const w = world()
  const stream = new EventStream(w.environment)
  stream.subscribe(() => {})
  const first = w.current()
  first.onopen()
  w.advance(SILENT_MS - 1)
  send(first, { type: 'ping' })
  w.advance(SILENT_MS - 1)
  assert.equal(w.current(), first)
  w.advance(1)
  assert.equal(first.closedWith, 1000)
  assert.equal(w.current(), null)
  w.advance(RETRY_FIRST_MS)
  assert.notEqual(w.current(), first)
  assert.equal(w.sockets.length, 2)
})

test('signed_out stops retries until the page asks again', () => {
  const w = world()
  const stream = new EventStream(w.environment)
  const seen = []
  stream.subscribe(event => seen.push(event.type))
  const socket = w.current()
  socket.onopen()
  send(socket, { type: 'signed_out' })
  assert.equal(socket.closedWith, 1000)
  assert.equal(w.timers.size, 0)
  w.advance(10 * RETRY_LONGEST_MS)
  assert.equal(w.sockets.length, 1)
  stream.subscribe(() => {})
  assert.equal(w.sockets.length, 2)
  assert.deepEqual(seen, ['reconnect'])
})

test('hidden, offline and signed-out pages close the socket, and showing the page reopens it', () => {
  const w = world()
  const stream = new EventStream(w.environment)
  stream.subscribe(() => {})
  w.current().onopen()
  w.state.visible = false
  w.fire('document:visibilitychange')
  assert.equal(w.current(), null)
  assert.equal(w.timers.size, 0)
  w.state.visible = true
  w.fire('document:visibilitychange')
  assert.equal(w.sockets.length, 2)
  w.state.online = false
  w.fire('window:offline')
  assert.equal(w.current(), null)
  w.fire('window:online')
  assert.equal(w.sockets.length, 2)
  w.state.online = true
  w.fire('window:online')
  assert.equal(w.sockets.length, 3)
  w.fire('window:slate-signed-out')
  assert.equal(w.current(), null)
  assert.equal(w.timers.size, 0)
})

test('a reply from the service reopens a closed stream at once, and a failed one does not', () => {
  const w = world()
  const stream = new EventStream(w.environment)
  stream.subscribe(() => {})
  w.current().onopen()
  w.current().onclose()
  assert.equal(w.timers.size, 1)
  w.fire('window:slate-network', { detail: false })
  assert.equal(w.sockets.length, 1)
  w.fire('window:slate-network', { detail: true })
  assert.equal(w.sockets.length, 2)
  assert.equal(w.timers.size, 0)
  w.fire('window:slate-network', { detail: true })
  assert.equal(w.sockets.length, 2)
})

test('nothing reconnects while the browser is offline, even when a retry comes due', () => {
  const w = world()
  const stream = new EventStream(w.environment)
  stream.subscribe(() => {})
  w.current().onclose()
  w.state.online = false
  w.advance(10 * RETRY_LONGEST_MS)
  assert.equal(w.sockets.length, 1)
  assert.equal(w.timers.size, 0)
  w.fire('window:slate-network', { detail: true })
  assert.equal(w.sockets.length, 1)
  w.state.online = true
  w.fire('window:online')
  assert.equal(w.sockets.length, 2)
})

test('the last listener leaving closes the socket and cancels any retry', () => {
  const w = world()
  const stream = new EventStream(w.environment)
  const leave = stream.subscribe(() => {})
  w.current().onclose()
  assert.equal(w.timers.size, 1)
  leave()
  assert.equal(w.timers.size, 0)
  w.advance(10 * RETRY_LONGEST_MS)
  assert.equal(w.sockets.length, 1)
})

test('without WebSocket support nothing opens and nothing retries', () => {
  const w = world()
  w.state.hasSocket = false
  const stream = new EventStream(w.environment)
  stream.subscribe(() => {})
  assert.equal(w.sockets.length, 0)
  assert.equal(w.timers.size, 0)
})

const action = fc.oneof(
  fc.constant(['subscribe']),
  fc.constant(['unsubscribe']),
  fc.constant(['open']),
  fc.constant(['close']),
  fc.constant(['error']),
  fc.constant(['signed_out']),
  fc.constant(['ping']),
  fc.constant(['junk']),
  fc.constant(['hide']),
  fc.constant(['show']),
  fc.constant(['offline']),
  fc.constant(['online']),
  fc.constant(['reached']),
  fc.constant(['unreached']),
  fc.tuple(fc.constant('event'), fc.integer({ min: 0, max: 1_000_000 })),
  fc.tuple(fc.constant('wait'), fc.integer({ min: 0, max: 2 * SILENT_MS })),
)

test('any sequence keeps one live socket at most, opens only when wanted, and delivers each event once in order', () => {
  fc.assert(
    fc.property(fc.array(action, { maxLength: 80 }), fc.double({ min: 0, max: 1, noNaN: true, maxExcluded: true }), (actions, seed) => {
      const w = world({ seed })
      const stream = new EventStream(w.environment)
      const seen = []
      const expected = []
      const leaves = []
      let opened = 0
      for (const [kind, value] of actions) {
        const socket = w.current()
        if (kind === 'subscribe') leaves.push(stream.subscribe(event => { if (event.type !== 'reconnect') seen.push(event.sequence) }))
        else if (kind === 'unsubscribe' && leaves.length) leaves.pop()()
        else if (kind === 'open' && socket && !socket.opened) { socket.opened = true; socket.onopen(); opened++ }
        else if (kind === 'close' && socket) socket.onclose()
        else if (kind === 'error' && socket) socket.onerror()
        else if (kind === 'signed_out' && socket?.opened) send(socket, { type: 'signed_out' })
        else if (kind === 'ping' && socket?.opened) send(socket, { type: 'ping' })
        else if (kind === 'junk' && socket?.opened) send(socket, '{')
        else if (kind === 'hide') { w.state.visible = false; w.fire('document:visibilitychange') }
        else if (kind === 'show') { w.state.visible = true; w.fire('document:visibilitychange') }
        else if (kind === 'offline') { w.state.online = false; w.fire('window:offline') }
        else if (kind === 'online') { w.state.online = true; w.fire('window:online') }
        else if (kind === 'reached') w.fire('window:slate-network', { detail: true })
        else if (kind === 'unreached') w.fire('window:slate-network', { detail: false })
        else if (kind === 'event' && socket?.opened) {
          send(socket, { type: 'devices', sequence: value })
          for (let listener = 0; listener < leaves.length; listener++) expected.push(value)
        } else if (kind === 'wait') w.advance(value)
        const now = w.current()
        if (now) {
          assert.ok(leaves.length > 0, 'a socket is live with no listener')
          assert.ok(w.state.visible && w.state.online, 'a socket is live while hidden or offline')
        }
        if (leaves.length === 0 || !w.state.visible || !w.state.online) assert.equal(w.current(), null)
        if (!now) assert.equal(stream.connected, false)
        for (const timer of w.timers.values()) assert.ok(timer.ms <= Math.max(RETRY_LONGEST_MS, SILENT_MS))
        for (const item of w.sockets) if (item !== now) assert.equal(item.closedWith, 1000, 'a replaced socket was left open')
      }
      assert.deepEqual(seen, expected)
      assert.ok(opened <= w.sockets.length)
    }),
    { numRuns: 2000 },
  )
})
