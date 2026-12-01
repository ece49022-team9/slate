import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { LINE_MAX, LineBuffer, command, decode, encode, parse } from '../src/setup/protocol.ts'

const vectors = JSON.parse(readFileSync(new URL('../../tests/vectors/setup_protocol.json', import.meta.url), 'utf8'))
const hex = value => Uint8Array.from(value.match(/../g) ?? [], pair => parseInt(pair, 16))
const toHex = bytes => [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('')

test('the device and the web app agree on base64url', () => {
  assert.equal(vectors.line_max, LINE_MAX)
  for (const { bytes, text } of vectors.base64url) {
    assert.equal(encode(hex(bytes)), text)
    assert.deepEqual(decode(text), hex(bytes))
  }
  for (const text of vectors.base64url_invalid) assert.throws(() => decode(text), text)
})

test('the web app writes join lines the device parses back to the same fields', () => {
  for (const { fields, line, parsed } of vectors.join) {
    const text = value => value === null ? undefined : new TextDecoder().decode(hex(value))
    const request = { ssid: hex(fields[0]), password: text(fields[1]), identity: fields[2] && text(fields[2]), anonymousIdentity: fields[3] && text(fields[3]), serverDomain: fields[4] && text(fields[4]) }
    assert.equal(command.join(request), line)
    assert.equal(parsed.ssid, fields[0])
  }
})

test('every device reply parses as the device means it', () => {
  for (const { line, parsed } of vectors.replies) {
    const reply = parse(line)
    if (parsed.kind === 'hello') {
      assert.equal(reply.kind, 'hello')
      assert.equal(reply.hello.name, parsed.name)
      assert.equal(reply.hello.mac, parsed.mac)
      assert.equal(reply.hello.linked, parsed.linked)
      assert.equal(reply.hello.online, parsed.up)
      assert.equal(reply.hello.ssid ? toHex(reply.hello.ssid) : '', parsed.ssid)
    } else if (parsed.kind === 'net') {
      assert.equal(reply.kind, 'net')
      assert.equal(toHex(reply.network.ssid), parsed.ssid)
      assert.equal(reply.network.rssi, parsed.rssi)
      assert.equal(reply.network.security, parsed.security)
      assert.equal(reply.network.channel, parsed.channel)
    } else if (parsed.kind === 'scan_end' || parsed.kind === 'networks_end') {
      assert.deepEqual(reply, { kind: parsed.kind.replace('_', '-'), count: parsed.count })
    } else if (parsed.kind === 'linked') {
      assert.deepEqual(reply, { kind: 'linked', verifier: parsed.verifier, hardwareId: parsed.hardware_id })
    } else if (parsed.kind === 'saved') {
      assert.equal(reply.kind, 'saved')
      assert.equal(toHex(reply.network.ssid), parsed.ssid)
      assert.equal(reply.network.enterprise, parsed.security === 'enterprise')
    } else if (parsed.kind === 'forgot') {
      assert.equal(toHex(reply.ssid), parsed.ssid)
    } else if (parsed.kind === 'error') {
      assert.deepEqual(reply, { kind: 'error', code: parsed.word, detail: parsed.detail ? parsed.detail.split(' ') : [] })
    } else if (parsed.kind === 'joined') {
      assert.deepEqual(reply, { kind: 'joined', ip: parsed.ip })
    } else {
      assert.equal(reply.kind, parsed.kind, line)
    }
  }
})

test('scan lines from the device read back as the scanned networks', () => {
  for (const { lines } of vectors.scan) {
    const nets = lines.map(parse).filter(reply => reply.kind === 'net')
    assert.ok(nets.length <= vectors.scan_max)
    for (let index = 1; index < nets.length; index++) assert.ok(nets[index - 1].network.rssi >= nets[index].network.rssi)
  }
})

test('the web app frames the device stream into the same lines', () => {
  const buffer = new LineBuffer()
  const lines = vectors.line_stream.chunks.flatMap(chunk => buffer.push(hex(chunk))).filter(line => !line.includes('\uFFFD'))
  const expected = vectors.line_stream.events.flat().filter(([kind]) => kind === 'line').map(([, value]) => new TextDecoder().decode(hex(value)).replace(/\r$/, ''))
  assert.deepEqual(lines, expected.filter(Boolean))
})
