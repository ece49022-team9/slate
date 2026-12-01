import assert from 'node:assert/strict'
import { test } from 'node:test'
import fc from 'fast-check'
import { LINE_MAX, LineBuffer, bars, caLines, chunks, command, decode, encode, failure, parse } from '../src/setup/protocol.ts'

const bytes = fc.uint8Array({ minLength: 1, maxLength: 32 })

test('base64url round trips any bytes and never emits padding or + /', () => {
  fc.assert(fc.property(fc.uint8Array({ maxLength: 200 }), value => {
    const text = encode(value)
    assert.match(text, /^[A-Za-z0-9_-]*$/)
    assert.deepEqual(decode(text), value)
  }))
  assert.equal(encode('Sudarshan’s iPhone'), 'U3VkYXJzaGFu4oCZcyBpUGhvbmU')
  assert.throws(() => decode('a+b'))
})

test('join puts each field in one word, enterprise fields only when given', () => {
  fc.assert(fc.property(bytes, fc.string({ maxLength: 64 }), fc.option(fc.string({ minLength: 1, maxLength: 127 })), (ssid, password, identity) => {
    const line = command.join({ ssid, password, identity: identity ?? undefined })
    const words = line.split(' ')
    assert.equal(words[0], 'join')
    assert.equal(words.length, identity ? 4 : 3)
    assert.deepEqual(decode(words[1]), ssid)
    assert.equal(new TextDecoder().decode(decode(words[2])), password)
    assert.ok(!line.includes('\n'))
  }))
  const ssid = new TextEncoder().encode('eduroam')
  assert.equal(command.join({ ssid, password: 'p', identity: 'me@purdue.edu', serverDomain: 'radius.purdue.edu' }).split(' ').length, 6)
  assert.equal(command.join({ ssid, password: 'p', identity: 'me@purdue.edu', anonymousIdentity: 'anonymous@purdue.edu' }).split(' ').length, 5)
})

test('link takes only a bare origin', () => {
  assert.equal(command.link('https://slate.example/'), 'link https://slate.example')
  assert.equal(command.link('http://10.0.2.2:8000'), 'link http://10.0.2.2:8000')
  for (const bad of ['wss://slate.example', 'https://slate.example/api', 'https://slate.example/?x=1', 'ftp://x']) {
    assert.throws(() => command.link(bad), bad)
  }
})

test('replies parse into typed events', () => {
  assert.deepEqual(parse('hello v=2 name=Slate-A42F mac=a4:cf:12:34:56:78 linked=1 net=up ssid=SG9tZQ'), {
    kind: 'hello',
    hello: { name: 'Slate-A42F', mac: 'a4:cf:12:34:56:78', linked: true, online: true, ssid: new TextEncoder().encode('Home') },
  })
  assert.deepEqual(parse('hello v=2 name=Slate-A42F mac=a4:cf:12:34:56:78 linked=0 net=down ssid=').hello.ssid, null)
  const net = parse(`net -55 wpa2 6 ${encode('Sudarshan’s iPhone')}`)
  assert.equal(net.kind, 'net')
  assert.equal(net.network.name, 'Sudarshan’s iPhone')
  assert.equal(net.network.security, 'wpa2')
  assert.equal(parse('net -55 wpa9 6 SG9tZQ').network.security, 'other')
  assert.deepEqual(parse('scan end 5'), { kind: 'scan-end', count: 5 })
  assert.deepEqual(parse(`linked ${'a'.repeat(64)} a4cf12345678`), { kind: 'linked', verifier: 'a'.repeat(64), hardwareId: 'a4cf12345678' })
  assert.equal(parse(`linked ${'A'.repeat(64)} a4cf12345678`).kind, 'other')
  assert.deepEqual(parse('joined 192.168.1.20'), { kind: 'joined', ip: '192.168.1.20' })
  assert.deepEqual(parse('error join wrong_password'), { kind: 'error', code: 'join', detail: ['wrong_password'] })
  assert.deepEqual(parse('error portal'), { kind: 'error', code: 'portal', detail: [] })
  assert.equal(parse(`saved ${encode('Home')} personal`).network.enterprise, false)
  assert.equal(parse('net -55 wpa2 6 !!!').kind, 'other')
  assert.equal(failure(['wrong_password']), 'wrong_password')
  assert.equal(failure(['nonsense']), 'timeout')
})

test('any byte stream split anywhere yields the same lines', () => {
  fc.assert(fc.property(
    fc.array(fc.stringMatching(/^[ -~]{1,120}$/), { minLength: 1, maxLength: 8 }),
    fc.array(fc.integer({ min: 1, max: 40 }), { minLength: 1, maxLength: 20 }),
    (lines, cuts) => {
      const stream = new TextEncoder().encode(lines.map(line => `${line}\n`).join(''))
      const buffer = new LineBuffer()
      const seen = []
      let offset = 0
      let index = 0
      while (offset < stream.length) {
        const size = cuts[index++ % cuts.length]
        seen.push(...buffer.push(stream.slice(offset, offset + size)))
        offset += size
      }
      assert.deepEqual(seen, lines.filter(line => line.length > 0))
    },
  ))
})

test('an overlong line is dropped whole and the next line still parses', () => {
  const buffer = new LineBuffer()
  const long = new TextEncoder().encode(`${'x'.repeat(LINE_MAX + 5)}\nscan end 1\n`)
  assert.deepEqual(buffer.push(long), ['scan end 1'])
})

test('outgoing lines split into MTU sized chunks that rebuild the line', () => {
  fc.assert(fc.property(fc.stringMatching(/^[ -~]{1,700}$/), fc.integer({ min: 20, max: 250 }), (line, size) => {
    const parts = chunks(line, size)
    assert.ok(parts.every(part => part.length <= size))
    assert.deepEqual(new LineBuffer().push(Uint8Array.from(parts.flatMap(part => [...part]))), [line])
  }))
  assert.throws(() => chunks('x'.repeat(LINE_MAX + 1), 100))
})

test('signal bars and CA lines', () => {
  assert.deepEqual([-40, -60, -70, -80, -95].map(bars), [4, 3, 2, 1, 0])
  assert.deepEqual(caLines('-----BEGIN CERTIFICATE-----\r\nAAAA\n\n-----END CERTIFICATE-----\n'), ['-----BEGIN CERTIFICATE-----', 'AAAA', '-----END CERTIFICATE-----'])
})
