import assert from 'node:assert/strict'
import test from 'node:test'
import fc from 'fast-check'
import { ApiError, NetworkError, ServiceUnreachable, bootstrapFrom, interpret } from '../src/api.ts'
import {
  RETRY_FIRST_MS,
  RETRY_LONGEST_MS,
  Reconnector,
  bannerFor,
  currentHint,
  decideSession,
  probeOf,
  pushHint,
  retryDelay,
  screenFor,
  subscribeHint,
} from '../src/connection.ts'

const quiet = console.warn
console.warn = () => {}
test.after(() => { console.warn = quiet })

const cachedArb = fc.constantFrom(true, false, undefined)
const lostArb = fc.constantFrom({ kind: 'offline' }, { kind: 'unreachable' })
const probeArb = fc.oneof(
  fc.boolean().map(signedIn => ({ kind: 'boot', signedIn })),
  lostArb,
  fc.string().map(message => ({ kind: 'invite_rejected', message })),
  fc.string().map(message => ({ kind: 'failed', message })),
)

function json(status, body) {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
}

function text(status, body) {
  return new Response(body, { status, headers: { 'content-type': 'text/plain' } })
}

test('losing the network or the service never changes who is signed in and never shows an error', () => {
  fc.assert(fc.property(cachedArb, lostArb, fc.boolean(), (cached, probe, invite) => {
    const outcome = decideSession(cached, probe, invite)
    assert.equal(outcome.signedIn, cached)
    assert.equal(outcome.error, '')
    assert.equal(outcome.remember, null)
    assert.equal(outcome.reached, false)
    assert.equal(outcome.invitePending, invite)
  }))
})

test('only a reply from the service decides signed in or signed out', () => {
  fc.assert(fc.property(cachedArb, probeArb, fc.boolean(), (cached, probe, invite) => {
    const outcome = decideSession(cached, probe, invite)
    if (outcome.remember !== null) assert.equal(probe.kind, 'boot')
    if (outcome.signedIn !== cached) assert.equal(probe.kind, 'boot')
    if (probe.kind === 'boot') assert.equal(outcome.signedIn, probe.signedIn)
  }))
})

test('a signed-in owner keeps the signed-in view through any outage', () => {
  fc.assert(fc.property(fc.array(lostArb, { minLength: 1, maxLength: 20 }), fc.boolean(), fc.boolean(), (outages, invite, offline) => {
    let session = { signedIn: true, invitePending: false, error: '' }
    for (const probe of outages) {
      session = decideSession(session.signedIn, probe, invite)
      assert.equal(screenFor(session, true, offline), 'signed_in')
    }
  }))
})

test('a visitor offline sees one sign-in state with no error, or the saved-link state', () => {
  fc.assert(fc.property(fc.constantFrom(false, undefined), lostArb, fc.boolean(), (cached, probe, invite) => {
    const session = decideSession(cached, probe, invite)
    const screen = screenFor(session, true, true)
    assert.equal(screen, invite ? 'invite_waiting' : 'sign_in_offline')
    assert.equal(session.error, '')
  }))
})

test('nothing renders before the first check unless the browser remembers the owner', () => {
  assert.equal(screenFor({ signedIn: undefined, invitePending: false, error: '' }, false, true), 'blank')
  assert.equal(screenFor({ signedIn: true, invitePending: false, error: '' }, false, true), 'signed_in')
  assert.equal(screenFor({ signedIn: false, invitePending: false, error: '' }, false, false), 'sign_in')
})

test('probeOf sorts failures into offline, unreachable, signed out and rejected', () => {
  assert.deepEqual(probeOf(new ServiceUnreachable(404, 'x')), { kind: 'unreachable' })
  assert.deepEqual(probeOf(new NetworkError('Failed to fetch')), { kind: 'offline' })
  assert.deepEqual(probeOf(new ApiError(401, 'Open your Slate setup link to sign in')), { kind: 'boot', signedIn: false })
  assert.deepEqual(probeOf(new ApiError(404, 'No such invite'), true), { kind: 'invite_rejected', message: 'No such invite' })
  assert.deepEqual(probeOf(new ApiError(500, 'boom')), { kind: 'failed', message: 'boom' })
})

test('a refused setup link shows the service sentence once, never doubled', () => {
  for (const said of ['That setup link was already used', 'That setup link expired; make a new one', 'That setup link is not valid']) {
    const outcome = decideSession(false, probeOf(new ApiError(410, said), true), true)
    assert.equal(outcome.error, said)
    assert.equal(outcome.error.match(/That setup link/g).length, 1)
  }
})

test('the banner is one message, only while offline or unreachable, and carries the page hint once', () => {
  fc.assert(fc.property(fc.boolean(), fc.boolean(), fc.string({ maxLength: 60 }), (online, reachable, hint) => {
    const banner = bannerFor({ online, reachable }, hint)
    if (online && reachable) {
      assert.equal(banner, null)
      return
    }
    assert.ok(banner)
    assert.equal(banner.word, online ? 'Reconnecting' : 'Offline')
    assert.ok(!/signed out/i.test(banner.text))
    if (hint) assert.ok(banner.text.endsWith(` ${hint}`))
  }))
})

test('retry delays start near two seconds, grow, and never pass thirty seconds', () => {
  fc.assert(fc.property(fc.nat({ max: 200 }), fc.double({ min: 0, max: 1, noNaN: true }), (attempt, roll) => {
    const delay = retryDelay(attempt, () => roll)
    assert.ok(delay >= RETRY_FIRST_MS * 0.8 - 1)
    assert.ok(delay <= RETRY_LONGEST_MS)
    assert.ok(retryDelay(attempt + 1, () => roll) >= delay)
  }))
})

test('page hints stack so the newest page wins and leaving restores the one below', () => {
  const seen = []
  const stop = subscribeHint(hint => seen.push(hint))
  const leaveHome = pushHint('home')
  const leaveSetup = pushHint('setup')
  assert.equal(currentHint(), 'setup')
  leaveSetup()
  assert.equal(currentHint(), 'home')
  leaveHome()
  assert.equal(currentHint(), '')
  stop()
  assert.deepEqual(seen, ['home', 'setup', 'home', ''])
})

test('replies the Slate service did not write count as unreachable, its own errors stay errors', async () => {
  await assert.rejects(interpret('GET', '/bootstrap', text(404, 'modal-http: invalid function call')), ServiceUnreachable)
  await assert.rejects(interpret('GET', '/devices', text(502, 'Bad Gateway')), ServiceUnreachable)
  await assert.rejects(interpret('GET', '/bootstrap', text(200, '<html>Sign in to the Wi-Fi</html>')), ServiceUnreachable)
  await assert.rejects(interpret('GET', '/devices', json(503, ['not', 'ours'])), ServiceUnreachable)
  await assert.rejects(interpret('GET', '/devices', json(401, { detail: 'Open your Slate setup link to sign in' })), error => error instanceof ApiError && !(error instanceof NetworkError) && error.status === 401)
  await assert.rejects(interpret('GET', '/wifi/eduroam', json(503, { detail: 'directory down' })), error => error instanceof ApiError && error.status === 503 && error.message === 'directory down')
  await assert.rejects(interpret('POST', '/devices', json(422, { detail: [{ loc: ['body'], msg: 'bad' }] })), error => error instanceof ApiError && error.status === 422)
  assert.deepEqual(await interpret('GET', '/bootstrap', json(200, { signed_in: true })), { signed_in: true })
  assert.equal(await interpret('DELETE', '/devices/x', new Response(null, { status: 204 })), undefined)
})

test('any non-success reply is either the service error shape or unreachable, never a signed-out guess', async () => {
  const statusArb = fc.integer({ min: 400, max: 599 })
  const bodyArb = fc.oneof(
    fc.string().map(value => ({ raw: value })),
    fc.jsonValue().map(value => ({ json: value })),
  )
  await fc.assert(fc.asyncProperty(statusArb, bodyArb, async (status, body) => {
    const response = 'raw' in body ? text(status, body.raw) : json(status, body.json)
    let thrown
    try {
      await interpret('GET', '/bootstrap', response)
    } catch (error) {
      thrown = error
    }
    assert.ok(thrown instanceof ApiError || thrown instanceof ServiceUnreachable)
    const ours = 'json' in body && typeof body.json === 'object' && body.json !== null && !Array.isArray(body.json) && 'detail' in body.json
    assert.equal(thrown instanceof ApiError, ours)
  }), { numRuns: 300 })
})

test('the early bootstrap fetch is read the same way as a normal call', async () => {
  assert.deepEqual(await bootstrapFrom(Promise.resolve(json(200, { signed_in: false }))), { signed_in: false })
  await assert.rejects(bootstrapFrom(Promise.resolve(new TypeError('Failed to fetch'))), error => error instanceof NetworkError && !(error instanceof ServiceUnreachable))
  await assert.rejects(bootstrapFrom(Promise.resolve(text(404, 'modal-http: invalid function call'))), ServiceUnreachable)
  await assert.rejects(bootstrapFrom(Promise.resolve(json(200, { hello: 1 }))), ServiceUnreachable)
  await assert.rejects(bootstrapFrom(Promise.resolve(text(200, '<!doctype html><title>Wi-Fi login</title>'))), ServiceUnreachable)
})

class FakeClock {
  constructor() { this.now = 0; this.timers = new Map(); this.next = 1 }
  set = (run, ms) => { const id = this.next++; this.timers.set(id, { at: this.now + ms, run }); return id }
  clear = id => { this.timers.delete(id) }
  pending() { return this.timers.size }
  advanceTo(time) {
    for (;;) {
      let soonest = null
      for (const [id, timer] of this.timers) if (timer.at <= time && (!soonest || timer.at < soonest[1].at)) soonest = [id, timer]
      if (!soonest) break
      this.timers.delete(soonest[0])
      this.now = soonest[1].at
      soonest[1].run()
    }
    this.now = time
  }
}

const flush = async () => { for (let i = 0; i < 5; i += 1) await Promise.resolve() }

const phaseArb = fc.record({
  state: fc.constantFrom('up', 'offline', 'service_down'),
  ms: fc.integer({ min: 100, max: 180_000 }),
})

async function simulate(phases, seed, { owner }) {
  const clock = new FakeClock()
  let state = phases[0].state
  let phaseIndex = 0
  let inFlight = 0
  let maxInFlight = 0
  const checks = []
  let session = { signedIn: owner ? true : undefined, invitePending: false, error: '' }
  const screens = []
  const check = async () => {
    inFlight += 1
    maxInFlight = Math.max(maxInFlight, inFlight)
    checks.push({ at: clock.now, state, phase: phaseIndex })
    await Promise.resolve()
    inFlight -= 1
    const probe = state === 'up' ? { kind: 'boot', signedIn: owner } : { kind: state === 'offline' ? 'offline' : 'unreachable' }
    session = decideSession(session.signedIn, probe, false)
    screens.push({ state, screen: screenFor(session, true, state !== 'up') })
    return state === 'up'
  }
  let roll = seed
  const random = () => { roll = (roll * 1103515245 + 12345) % 2147483648; return roll / 2147483648 }
  const loop = new Reconnector(check, () => state !== 'offline', clock, random)
  loop.kick()
  await flush()
  const recoveries = []
  for (const [index, phase] of phases.entries()) {
    phaseIndex = index
    const before = state
    state = phase.state
    if (before === 'offline' && state !== 'offline') loop.kick()
    if (before === 'up' && state === 'service_down') loop.noticeTrouble()
    if (before !== 'up' && state === 'up' && loop.waiting) recoveries.push({ at: clock.now, phase: index })
    await flush()
    const end = clock.now + phase.ms
    while (clock.now < end) {
      const step = Math.min(end, clock.now + 1000)
      clock.advanceTo(step)
      await flush()
    }
  }
  return { clock, checks, maxInFlight, screens, recoveries, loop }
}

test('simulated outages: the loop recovers within the longest delay, runs one check at a time, and stops polling once healthy', async () => {
  await fc.assert(fc.asyncProperty(fc.array(phaseArb, { minLength: 1, maxLength: 12 }), fc.nat(), fc.boolean(), async (phases, seed, owner) => {
    const run = await simulate(phases, seed, { owner })
    assert.ok(run.maxInFlight <= 1)
    for (const { at, phase } of run.recoveries) {
      if (phases[phase].ms <= RETRY_LONGEST_MS) continue
      const recovered = run.checks.find(item => item.phase === phase && item.state === 'up')
      assert.ok(recovered, 'never rechecked while the service was back up')
      assert.ok(recovered.at - at <= RETRY_LONGEST_MS, `recovered ${recovered.at - at} ms after the service came back`)
    }
    const last = run.checks.at(-1)
    if (last && last.state === 'up') {
      const after = run.checks.filter(item => item.at > last.at)
      assert.equal(after.length, 0)
      assert.equal(run.clock.pending(), 0)
    }
    phases.forEach((phase, index) => {
      if (phase.state !== 'offline') return
      assert.ok(run.checks.filter(item => item.phase === index).length <= 1, 'polled while the browser was offline')
    })
    if (owner) for (const { screen } of run.screens) assert.equal(screen, 'signed_in')
    else for (const { state, screen } of run.screens) assert.equal(screen, state === 'up' ? 'sign_in' : 'sign_in_offline')
    run.loop.stop()
  }), { numRuns: 200 })
})

test('simulated outage load: a ten minute service outage costs a bounded number of checks', async () => {
  const run = await simulate([{ state: 'service_down', ms: 600_000 }, { state: 'up', ms: 60_000 }], 7, { owner: true })
  const during = run.checks.filter(item => item.state === 'service_down').length
  assert.ok(during <= 4 + Math.ceil(600_000 / (RETRY_LONGEST_MS * 0.8)), `${during} checks in ten minutes`)
  assert.ok(during >= 600_000 / RETRY_LONGEST_MS - 1)
  assert.equal(run.checks.filter(item => item.state === 'up').length, 1)
})

test('a healthy service gets exactly one check, the same as before the change', async () => {
  const run = await simulate([{ state: 'up', ms: 3_600_000 }], 1, { owner: true })
  assert.equal(run.checks.length, 1)
  assert.equal(run.clock.pending(), 0)
})

test('while the browser is offline the loop waits for the online event instead of polling', async () => {
  const run = await simulate([{ state: 'offline', ms: 600_000 }], 3, { owner: true })
  assert.equal(run.checks.length, 1)
  assert.equal(run.clock.pending(), 0)
})

test('every setup step offline gets one plain hint that never says signed out', async () => {
  const { offlineHintFor } = await import('../src/setup/hints.ts')
  const phases = ['connect', 'reopening', 'hotspot', 'pairing', 'linking', 'relink', 'wifi', 'joining', 'reaching', 'unreached', 'portal', 'hello', 'finished']
  for (const wifiOnly of [false, true]) {
    for (const name of phases) {
      const hint = offlineHintFor({ name, network: 'Home' }, wifiOnly)
      assert.ok(!/signed out|undefined/i.test(hint), `${name}: ${hint}`)
      assert.ok(!/[—–;]/.test(hint), `${name}: ${hint}`)
      const banner = bannerFor({ online: false, reachable: false }, hint)
      assert.equal(banner.text.match(/No internet connection/g).length, 1)
    }
  }
  assert.match(offlineHintFor({ name: 'connect' }, true), /still/)
  assert.match(offlineHintFor({ name: 'wifi' }, false), /still/)
  assert.match(offlineHintFor({ name: 'hotspot' }, false), /Slate’s Wi-Fi/)
  assert.match(offlineHintFor({ name: 'reaching', network: 'Home' }, false), /joining Home/)
})

test('401 from /owner/login and /owner/session does not emit slate-signed-out while protected routes do', async () => {
  const dispatched = []
  const previousWindow = globalThis.window
  globalThis.window = {
    dispatchEvent(event) {
      dispatched.push(event.type)
      return true
    },
  }
  try {
    await assert.rejects(
      interpret('POST', '/owner/login', json(401, { detail: 'Incorrect username or password' })),
      error => error instanceof ApiError && error.status === 401 && error.message === 'Incorrect username or password',
    )
    assert.ok(!dispatched.includes('slate-signed-out'))

    dispatched.length = 0
    await assert.rejects(
      interpret('POST', '/owner/session', json(401, { detail: 'That setup link is not valid' })),
      error => error instanceof ApiError && error.status === 401,
    )
    assert.ok(!dispatched.includes('slate-signed-out'))

    dispatched.length = 0
    await assert.rejects(
      interpret('GET', '/devices', json(401, { detail: 'Open your Slate setup link to sign in' })),
      error => error instanceof ApiError && error.status === 401,
    )
    assert.ok(dispatched.includes('slate-signed-out'))
  } finally {
    if (previousWindow === undefined) delete globalThis.window
    else globalThis.window = previousWindow
  }
})

