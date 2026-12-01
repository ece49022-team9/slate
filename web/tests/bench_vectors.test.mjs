import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import {
  CRC_SIZE,
  HEADER_SIZE,
  VERSION,
  encodeScreenFrame,
  rgb565ToRgb888,
  scan,
} from '../src/bench/screenFrame.ts'
import { SerialLink } from '../src/bench/serialLink.ts'

const vectors = JSON.parse(
  readFileSync(new URL('../../tests/vectors/serial_frames.json', import.meta.url), 'utf8'),
)

const fromHex = value =>
  Uint8Array.from(value.match(/../g) ?? [], pair => parseInt(pair, 16))
const toHex = bytes =>
  [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('')

test('header constants and rgb565 expansion match Python byte for byte', () => {
  assert.equal(VERSION, vectors.version)
  assert.equal(HEADER_SIZE, vectors.header_size)
  assert.equal(CRC_SIZE, vectors.crc_size)
  for (const { pixel, rgb } of vectors.rgb565) {
    assert.deepEqual(rgb565ToRgb888(pixel), rgb, `pixel 0x${pixel.toString(16)}`)
  }
})

test('screen frame encoding agrees byte for byte with Python', () => {
  for (const entry of vectors.encodes) {
    const pixels = Uint16Array.from(entry.pixels)
    const wire = encodeScreenFrame(pixels, entry.width, entry.height, {
      frame: entry.frame,
      flags: entry.flags,
      copyUs: entry.copy_us,
      format: entry.form,
    })
    assert.equal(toHex(wire), entry.wire, entry.name)
    const scanned = scan(wire)
    assert.equal(scanned.kind, 'frame', entry.name)
    assert.equal(scanned.frame.format, entry.expected_format, entry.name)
  }
})

test('screen frame scanner agrees with Python on valid, partial, bogus and damaged frames', () => {
  for (const entry of vectors.scans) {
    const result = scan(fromHex(entry.data))
    assert.equal(result.kind, entry.kind, entry.name)
    assert.equal(result.size, entry.size, entry.name)
    assert.equal(result.error !== null, entry.has_error, entry.name)
    if (entry.frame) {
      assert.ok(result.frame, entry.name)
      assert.equal(result.frame.width, entry.frame.width, entry.name)
      assert.equal(result.frame.height, entry.frame.height, entry.name)
      assert.equal(result.frame.frame, entry.frame.frame, entry.name)
      assert.equal(result.frame.flags, entry.frame.flags, entry.name)
      assert.equal(result.frame.format, entry.frame.format, entry.name)
      assert.equal(result.frame.copyUs, entry.frame.copy_us, entry.name)
      assert.equal(result.frame.wireBytes, entry.frame.wire_bytes, entry.name)
      assert.deepEqual([...result.frame.pixels], entry.frame.pixels, entry.name)
    } else {
      assert.equal(result.frame, null, entry.name)
    }
  }
})

test('serial link stream framing agrees with Python across interleaved chunked streams', () => {
  for (const entry of vectors.streams) {
    const seenFrames = []
    const link = new SerialLink(
      () => {},
      {
        onScreen(frame) {
          seenFrames.push({
            width: frame.width,
            height: frame.height,
            frame: frame.frame,
            flags: frame.flags,
            format: frame.format,
            copy_us: frame.copyUs,
            wire_bytes: frame.wireBytes,
            pixels: [...frame.pixels],
          })
        },
      },
      { retainAudio: true },
    )
    for (const chunk of entry.chunks) {
      link.feed(fromHex(chunk))
    }
    assert.deepEqual(link.lines, entry.lines, entry.name)
    assert.deepEqual(link.audio.map(toHex), entry.audio, entry.name)
    assert.deepEqual(seenFrames, entry.frames, entry.name)
    assert.equal(link.screenErrors.length, entry.screen_error_count, entry.name)
  }
})
