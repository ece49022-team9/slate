import assert from 'node:assert/strict'
import { test } from 'node:test'
import fc from 'fast-check'
import { EventStream } from '../src/events.ts'
import { RETRY_LONGEST_MS, retryDelay } from '../src/retry.ts'

const SILENT_MS = 60_000
const saved = {
  setTimeout: globalThis.setTimeout,
  clearTimeout: globalThis.clearTimeout,
  random: Math.random,
  warn: console.warn,
  navigator: Object.getOwnPropertyDescriptor(globalThis, 'navigator'),
}

function restore() {
  globalThis.setTimeout = saved.setTimeout
  globalThis.clearTimeout = saved.clearTimeout
  Math.random = saved.random
  console.warn = saved.warn
  for (const name of ['WebSocket', 'document', 'window', 'location']) delete globalThis[name]
  if (saved.navigator) Object.defineProperty(globalThis, 'navigator', saved.navigator)
  else delete globalThis.navigator
}

function world({ seed = 0.5 } = {}) {
  const sockets = []
  const timers = new Map()
  const handlers = new Map()
  const state = { visible: true, online: true }
  let now = 0
  let nextTimer = 1
  class Socket {
    constructor(url) {
      this.url = url
      this.closed = false
      this.onopen = this.onmessage = this.onclose = null
      sockets.push(this)
    }
    close() { this.closed = true }
  }
  globalThis.WebSocket = Socket
  globalThis.location = { origin: 'https://slate.test' }
  globalThis.document = {
    get hidden() { return !state.visible },
    addEventListener: (name, handler) => handlers.set(`document:${name}`, handler),
  }
  globalThis.window = { addEventListener: (name, handler) => handlers.set(`window:${name}`, handler) }
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { get onLine() { return state.online } } })
  globalThis.setTimeout = (run, ms) => {
    const id = nextTimer++
    timers.set(id, { at: now + ms, ms, run })
    return id
  }
  globalThis.clearTimeout = id => { timers.delete(id) }
  Math.random = () => seed
  console.warn = () => {}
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
  const current = () => {
    const live = sockets.filter(socket => !socket.closed)
    assert.ok(live.length <= 1, 'more than one live socket')
    return live[0] ?? null
  }
  const fire = (name, event) => handlers.get(name)?.(event)
  const only = () => {
    assert.equal(timers.size, 1)
    return [...timers.values()][0]
  }
  return { sockets, timers, state, advance, current, fire, only }
}

function run(name, body) {
  test(name, () => {
    try {
      body()
    } finally {
      restore()
    }
  })
}

const send = (socket, value) => socket.onmessage({ data: typeof value === 'string' ? value : JSON.stringify(value) })

run('it opens one socket to the events path and emits reconnect once it opens', () => {
  const w = world()
  const stream = new EventStream()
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

run('a page served over plain http opens a plain ws socket', () => {
  const w = world()
  globalThis.location = { origin: 'http://127.0.0.1:5173' }
  new EventStream().subscribe(() => {})
  assert.equal(w.sockets[0].url, 'ws://127.0.0.1:5173/api/events')
})

run('events arrive in order, pings and junk are ignored, and nothing is emitted twice', () => {
  const w = world()
  const stream = new EventStream()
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

run('a dropped connection retries on the shared 2 s to 30 s schedule and emits reconnect again', () => {
  const w = world({ seed: 1 })
  const stream = new EventStream()
  const seen = []
  stream.subscribe(event => seen.push(event.type))
  const waits = []
  for (let attempt = 0; attempt < 8; attempt++) {
    w.current().onclose()
    assert.equal(stream.connected, false)
    assert.equal(w.current(), null)
    const timer = w.only()
    waits.push(timer.ms)
    w.advance(timer.ms)
    assert.equal(w.sockets.length, attempt + 2)
  }
  assert.deepEqual(waits, [0, 1, 2, 3, 4, 5, 6, 7].map(attempt => retryDelay(attempt, () => 1)))
  assert.deepEqual(waits, [2400, 4800, 9600, 19200, 30000, 30000, 30000, 30000])
  w.current().onopen()
  send(w.current(), { type: 'ping' })
  assert.deepEqual(seen, ['reconnect'])
  w.current().onclose()
  assert.equal(w.only().ms, retryDelay(0, () => 1))
  w.advance(w.only().ms)
  w.current().onopen()
  assert.deepEqual(seen, ['reconnect', 'reconnect'])
})

run('a server that accepts and closes before saying anything still backs off', () => {
  const w = world({ seed: 1 })
  new EventStream().subscribe(() => {})
  const waits = []
  for (let attempt = 0; attempt < 6; attempt++) {
    w.current().onopen()
    w.current().onclose()
    const timer = w.only()
    waits.push(timer.ms)
    w.advance(timer.ms)
  }
  assert.deepEqual(waits, [2400, 4800, 9600, 19200, 30000, 30000])
})

run('a stream that goes silent for a minute is replaced', () => {
  const w = world()
  new EventStream().subscribe(() => {})
  const first = w.current()
  first.onopen()
  w.advance(SILENT_MS - 1)
  send(first, { type: 'ping' })
  w.advance(SILENT_MS - 1)
  assert.equal(w.current(), first)
  w.advance(1)
  assert.equal(first.closed, true)
  assert.equal(w.current(), null)
  w.advance(retryDelay(0, () => 0.5))
  assert.notEqual(w.current(), first)
  assert.equal(w.sockets.length, 2)
})

run('signed_out stops retries until the page asks again', () => {
  const w = world()
  const stream = new EventStream()
  const seen = []
  stream.subscribe(event => seen.push(event.type))
  const socket = w.current()
  socket.onopen()
  send(socket, { type: 'signed_out' })
  assert.equal(socket.closed, true)
  assert.equal(w.timers.size, 0)
  w.advance(10 * RETRY_LONGEST_MS)
  assert.equal(w.sockets.length, 1)
  stream.subscribe(() => {})
  assert.equal(w.sockets.length, 2)
  assert.deepEqual(seen, ['reconnect'])
})

run('hidden, offline and signed-out pages close the socket, and showing the page reopens it', () => {
  const w = world()
  new EventStream().subscribe(() => {})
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

run('a reply from the service reopens a closed stream at once, and a failed one does not', () => {
  const w = world()
  new EventStream().subscribe(() => {})
  w.current().onopen()
  w.current().onclose()
  assert.equal(w.timers.size, 1)
  w.fire('window:slate-network', { detail: false })
  assert.equal(w.sockets.length, 1)
  w.fire('window:slate-network', { detail: true })
  assert.equal(w.sockets.length, 2)
  w.fire('window:slate-network', { detail: true })
  assert.equal(w.sockets.length, 2)
  w.current().onopen()
  assert.equal(w.only().ms, SILENT_MS)
})

run('nothing reconnects while the browser is offline, even when a retry comes due', () => {
  const w = world()
  new EventStream().subscribe(() => {})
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

run('the last listener leaving closes the socket and cancels any retry', () => {
  const w = world()
  const leave = new EventStream().subscribe(() => {})
  w.current().onclose()
  assert.equal(w.timers.size, 1)
  leave()
  assert.equal(w.timers.size, 0)
  w.advance(10 * RETRY_LONGEST_MS)
  assert.equal(w.sockets.length, 1)
})

run('a stream built where there is no window binds nothing and opens nothing', () => {
  const stream = new EventStream()
  assert.equal(stream.connected, false)
})

const action = fc.oneof(
  fc.constant(['subscribe']),
  fc.constant(['unsubscribe']),
  fc.constant(['open']),
  fc.constant(['close']),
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
      try {
        const stream = new EventStream()
        const seen = []
        const expected = []
        const leaves = []
        for (const [kind, value] of actions) {
          const socket = w.current()
          if (kind === 'subscribe') leaves.push(stream.subscribe(event => { if (event.type !== 'reconnect') seen.push(event.sequence) }))
          else if (kind === 'unsubscribe' && leaves.length) leaves.pop()()
          else if (kind === 'open' && socket && !socket.opened) { socket.opened = true; socket.onopen() }
          else if (kind === 'close' && socket) socket.onclose()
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
          if (!now) assert.equal(stream.connected, false)
          assert.ok(w.timers.size <= 1, 'more than one timer pending')
          for (const timer of w.timers.values()) assert.ok(timer.ms <= Math.max(RETRY_LONGEST_MS, SILENT_MS))
          if (!w.state.online || !w.state.visible || leaves.length === 0) assert.equal(now, null)
        }
        assert.deepEqual(seen, expected)
      } finally {
        restore()
      }
    }),
    { numRuns: 2000 },
  )
})
