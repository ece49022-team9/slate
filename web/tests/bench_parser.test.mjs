import assert from 'node:assert/strict'
import { test } from 'node:test'
import fc from 'fast-check'
import {
  CRC_SIZE,
  HEADER_SIZE,
  RAW,
  RUNS,
  decodeRuns,
  encodeRuns,
  encodeScreenFrame,
  rgb565ToRgba,
  scan,
} from '../src/bench/screenFrame.ts'
import { SerialLink } from '../src/bench/serialLink.ts'

const imageArb = fc
  .tuple(fc.integer({ min: 1, max: 20 }), fc.integer({ min: 1, max: 20 }), fc.integer({ min: 1, max: 6 }))
  .chain(([width, height, paletteSize]) =>
    fc
      .tuple(
        fc.array(fc.integer({ min: 0, max: 0xffff }), { minLength: paletteSize, maxLength: paletteSize }),
        fc.array(fc.integer({ min: 0, max: paletteSize - 1 }), {
          minLength: width * height,
          maxLength: width * height,
        }),
      )
      .map(([palette, picks]) => ({
        width,
        height,
        pixels: Uint16Array.from(picks, index => palette[index]),
      })),
  )

const asciiLineArb = fc
  .array(fc.integer({ min: 32, max: 126 }), { minLength: 0, maxLength: 40 })
  .map(codes => String.fromCharCode(...codes))

const audioArb = fc
  .array(fc.integer({ min: -32768, max: 32767 }), { minLength: 1, maxLength: 48 })
  .map(samples => {
    const out = new Uint8Array(samples.length * 2)
    const view = new DataView(out.buffer)
    for (let i = 0; i < samples.length; i++) view.setInt16(i * 2, samples[i], true)
    return out
  })

const streamItemArb = fc.oneof(
  asciiLineArb.map(text => ({ kind: 'line', value: text })),
  audioArb.map(pcm => ({ kind: 'audio', value: pcm })),
  imageArb.map(img => ({ kind: 'screen', value: img })),
)

const encoder = new TextEncoder()

function wireItem(item) {
  if (item.kind === 'line') return encoder.encode(`${item.value}\r\n`)
  if (item.kind === 'audio') {
    const out = new Uint8Array(3 + item.value.length)
    out[0] = 0
    out[1] = item.value.length & 0xff
    out[2] = item.value.length >>> 8
    out.set(item.value, 3)
    return out
  }
  return encodeScreenFrame(item.value.pixels, item.value.width, item.value.height, { frame: 7 })
}

function concatBytes(parts) {
  const total = parts.reduce((sum, part) => sum + part.length, 0)
  const out = new Uint8Array(total)
  let at = 0
  for (const part of parts) {
    out.set(part, at)
    at += part.length
  }
  return out
}

function feedWithCuts(stream, cuts) {
  const bounds = [...new Set([0, stream.length, ...cuts.map(cut => cut % (stream.length + 1))])].sort(
    (a, b) => a - b,
  )
  const screens = []
  const link = new SerialLink(
    () => {},
    { onScreen: frame => screens.push(frame) },
    { retainAudio: true },
  )
  for (let i = 0; i + 1 < bounds.length; i++) {
    link.feed(stream.subarray(bounds[i], bounds[i + 1]))
  }
  return { link, screens }
}

test('round-trips every random image across auto, raw and runs formats', () => {
  fc.assert(
    fc.property(imageArb, fc.constantFrom(null, RAW, RUNS), (img, form) => {
      if (form === RUNS && encodeRuns(img.pixels).length > 2 * img.pixels.length) return
      const wire = encodeScreenFrame(img.pixels, img.width, img.height, {
        frame: 42,
        flags: 1,
        copyUs: 99,
        format: form,
      })
      const result = scan(wire)
      assert.equal(result.kind, 'frame')
      assert.equal(result.size, wire.length)
      assert.equal(result.frame.frame, 42)
      assert.equal(result.frame.pattern, true)
      assert.equal(result.frame.copyUs, 99)
      assert.deepEqual(result.frame.pixels, img.pixels)
    }),
    { numRuns: 200 },
  )
})

test('any single flipped bit in a frame is rejected, skipped or held, never accepted wrong', () => {
  fc.assert(
    fc.property(imageArb, fc.integer({ min: 0, max: 100000 }), (img, pick) => {
      const wire = encodeScreenFrame(img.pixels, img.width, img.height)
      const bit = pick % (wire.length * 8)
      wire[bit >>> 3] ^= 1 << (bit & 7)
      const result = scan(wire)
      if (result.kind === 'frame') {
        assert.fail('a bit-flipped screen frame was accepted')
      }
      assert.ok(['bad', 'skip', 'more'].includes(result.kind))
    }),
    { numRuns: 200 },
  )
})

test('interleaved lines, audio and screen frames survive arbitrary chunk boundaries', () => {
  fc.assert(
    fc.property(
      fc.array(streamItemArb, { maxLength: 10 }),
      fc.array(fc.integer({ min: 0, max: 50000 }), { maxLength: 40 }),
      (items, cuts) => {
        const stream = concatBytes(items.map(wireItem))
        const { link, screens } = feedWithCuts(stream, cuts)
        const expectedLines = items.filter(i => i.kind === 'line').map(i => i.value)
        const expectedAudio = items.filter(i => i.kind === 'audio').map(i => i.value)
        const expectedScreens = items.filter(i => i.kind === 'screen').map(i => i.value)
        assert.deepEqual(link.lines, expectedLines)
        assert.deepEqual(link.audio, expectedAudio)
        assert.equal(screens.length, expectedScreens.length)
        for (let i = 0; i < screens.length; i++) {
          assert.deepEqual(screens[i].pixels, expectedScreens[i].pixels)
        }
        assert.deepEqual(link.screenErrors, [])
      },
    ),
    { numRuns: 150 },
  )
})

test('truncated frame resyncs cleanly to the next valid frame', () => {
  fc.assert(
    fc.property(
      imageArb,
      fc.integer({ min: 1, max: 5000 }),
      asciiLineArb,
      imageArb,
      fc.array(fc.integer({ min: 0, max: 50000 }), { maxLength: 25 }),
      (first, cut, middle, second, cuts) => {
        const firstWire = encodeScreenFrame(first.pixels, first.width, first.height, { frame: 1 })
        const keep = Math.max(HEADER_SIZE, firstWire.length - cut)
        const truncated = firstWire.subarray(0, keep)
        const secondWire = encodeScreenFrame(second.pixels, second.width, second.height, { frame: 2 })
        const stream = concatBytes([truncated, encoder.encode(`${middle}\r\n`), secondWire])
        const { screens } = feedWithCuts(stream, cuts)
        assert.ok(screens.length >= 1)
        assert.deepEqual(screens[screens.length - 1].pixels, second.pixels)
      },
    ),
    { numRuns: 100 },
  )
})

test('long runs and literals split at MAX_RUN and rgb565ToRgba fills alpha 255', () => {
  const flat = new Uint16Array(70_000)
  const runs = encodeRuns(flat)
  assert.equal(runs.length, 12)
  assert.deepEqual(decodeRuns(runs, flat.length), flat)

  const noise = Uint16Array.from({ length: 70_000 }, (_, i) => i & 0xffff)
  const litRuns = encodeRuns(noise)
  assert.equal(litRuns.length, 2 * noise.length + 6)
  assert.deepEqual(decodeRuns(litRuns, noise.length), noise)

  const frame = scan(encodeScreenFrame(noise, 280, 250))
  assert.equal(frame.kind, 'frame')
  assert.equal(frame.frame.format, RAW)
  assert.equal(frame.frame.wireBytes, HEADER_SIZE + noise.length * 2 + CRC_SIZE)

  const rgba = rgb565ToRgba(Uint16Array.from([0x0000, 0xf800, 0x07e0, 0x001f, 0xffff]))
  assert.deepEqual([...rgba], [
    0, 0, 0, 255,
    255, 0, 0, 255,
    0, 255, 0, 255,
    0, 0, 255, 255,
    255, 255, 255, 255,
  ])
})
