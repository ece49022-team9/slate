export const MAGIC = new Uint8Array([0x01, 0x53, 0x43, 0x52, 0x4e])
export const HEADER_SIZE = 24
export const CRC_SIZE = 4
export const VERSION = 1
export const RAW = 1
export const RUNS = 2
export const PATTERN = 1
export const MAX_SIDE = 1024
export const MAX_RUN = 0x7fff
export const REQUEST = new Uint8Array([0x76])

export type ScreenFormat = 'raw' | 'runs'

export type ScreenFrame = {
  width: number
  height: number
  frame: number
  flags: number
  format: number
  formatName: ScreenFormat
  pattern: boolean
  copyUs: number
  wireBytes: number
  pixels: Uint16Array
}

export type ScanKind = 'skip' | 'more' | 'bad' | 'frame'

export type ScanResult = {
  kind: ScanKind
  size: number
  frame: ScreenFrame | null
  error: string | null
}

const CRC_TABLE = (() => {
  const table = new Uint32Array(256)
  for (let i = 0; i < 256; i++) {
    let c = i
    for (let bit = 0; bit < 8; bit++) {
      c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1)
    }
    table[i] = c >>> 0
  }
  return table
})()

export function crc32(data: Uint8Array, start = 0, end = data.length): number {
  let crc = 0xffffffff
  for (let i = start; i < end; i++) {
    crc = CRC_TABLE[(crc ^ data[i]) & 0xff] ^ (crc >>> 8)
  }
  return (crc ^ 0xffffffff) >>> 0
}

export function rgb565ToRgb888(pixel: number): [number, number, number] {
  const r = (pixel >>> 11) & 31
  const g = (pixel >>> 5) & 63
  const b = pixel & 31
  return [(r << 3) | (r >>> 2), (g << 2) | (g >>> 4), (b << 3) | (b >>> 2)]
}

export function rgb565ToRgba(pixels: Uint16Array): Uint8ClampedArray {
  const out = new Uint8ClampedArray(pixels.length * 4)
  for (let i = 0; i < pixels.length; i++) {
    const p = pixels[i]
    const r = (p >>> 11) & 31
    const g = (p >>> 5) & 63
    const b = p & 31
    const at = i * 4
    out[at] = (r << 3) | (r >>> 2)
    out[at + 1] = (g << 2) | (g >>> 4)
    out[at + 2] = (b << 3) | (b >>> 2)
    out[at + 3] = 255
  }
  return out
}

export function encodeRuns(pixels: Uint16Array): Uint8Array {
  const count = pixels.length
  const out: number[] = []
  let i = 0
  while (i < count) {
    let run = 1
    while (i + run < count && run < MAX_RUN && pixels[i + run] === pixels[i]) {
      run++
    }
    if (run >= 3) {
      const token = 0x8000 | run
      const pixel = pixels[i]
      out.push(token & 0xff, token >>> 8, pixel & 0xff, pixel >>> 8)
      i += run
      continue
    }
    const start = i
    let literal = 0
    while (i < count && literal < MAX_RUN) {
      if (
        literal > 0 &&
        i + 2 < count &&
        pixels[i] === pixels[i + 1] &&
        pixels[i] === pixels[i + 2]
      ) {
        break
      }
      i++
      literal++
    }
    out.push(literal & 0xff, literal >>> 8)
    for (let k = 0; k < literal; k++) {
      const pixel = pixels[start + k]
      out.push(pixel & 0xff, pixel >>> 8)
    }
  }
  return Uint8Array.from(out)
}

export function decodeRuns(payload: Uint8Array, count: number): Uint16Array {
  if (payload.length % 2 !== 0) {
    throw new Error(`run-length payload has an odd length ${payload.length}`)
  }
  const wordCount = payload.length >>> 1
  const view = new DataView(payload.buffer, payload.byteOffset, payload.byteLength)
  const out = new Uint16Array(count)
  let total = 0
  let at = 0
  while (at < wordCount) {
    const token = view.getUint16(at * 2, true)
    at++
    const length = token & MAX_RUN
    if (!length) {
      throw new Error(`zero-length token at word ${at - 1}`)
    }
    if (token & 0x8000) {
      if (at >= wordCount) {
        throw new Error('run token without a pixel')
      }
      const pixel = view.getUint16(at * 2, true)
      at++
      if (total + length > count) {
        throw new Error(`payload decodes to more than ${count} pixels`)
      }
      out.fill(pixel, total, total + length)
      total += length
    } else {
      if (at + length > wordCount) {
        throw new Error('literal runs past the payload')
      }
      if (total + length > count) {
        throw new Error(`payload decodes to more than ${count} pixels`)
      }
      for (let k = 0; k < length; k++) {
        out[total + k] = view.getUint16((at + k) * 2, true)
      }
      at += length
      total += length
    }
  }
  if (total !== count) {
    throw new Error(`payload decodes to ${total} pixels, expected ${count}`)
  }
  return out
}

export function encodeScreenFrame(
  pixels: Uint16Array,
  width: number,
  height: number,
  options: { frame?: number; flags?: number; copyUs?: number; format?: number | null } = {},
): Uint8Array {
  if (pixels.length !== width * height) {
    throw new Error(`pixel count ${pixels.length} does not match ${width}x${height}`)
  }
  const frame = options.frame ?? 0
  const flags = options.flags ?? 0
  const copyUs = options.copyUs ?? 0
  const form = options.format ?? null
  const raw = new Uint8Array(pixels.length * 2)
  const rawView = new DataView(raw.buffer)
  for (let i = 0; i < pixels.length; i++) {
    rawView.setUint16(i * 2, pixels[i], true)
  }
  const runs = form === null || form === RUNS ? encodeRuns(pixels) : new Uint8Array(0)
  const useRuns = form === RUNS || (form === null && runs.length <= raw.length)
  const chosen = useRuns ? RUNS : RAW
  const payload = useRuns ? runs : raw

  const message = new Uint8Array(HEADER_SIZE + payload.length + CRC_SIZE)
  message.set(MAGIC, 0)
  const view = new DataView(message.buffer)
  view.setUint8(5, VERSION)
  view.setUint8(6, chosen)
  view.setUint8(7, flags)
  view.setUint16(8, width, true)
  view.setUint16(10, height, true)
  view.setUint32(12, frame >>> 0, true)
  view.setUint32(16, copyUs >>> 0, true)
  view.setUint32(20, payload.length >>> 0, true)
  message.set(payload, HEADER_SIZE)
  const checksum = crc32(message, MAGIC.length, HEADER_SIZE + payload.length)
  view.setUint32(HEADER_SIZE + payload.length, checksum, true)
  return message
}

function startsWithMagicPrefix(buffer: Uint8Array, offset: number, length: number): boolean {
  for (let i = 0; i < length; i++) {
    if (buffer[offset + i] !== MAGIC[i]) return false
  }
  return true
}

function findMagic(buffer: Uint8Array, from: number, limit = buffer.length): number {
  const last = Math.min(limit, buffer.length) - MAGIC.length
  for (let i = from; i <= last; i++) {
    if (
      buffer[i] === MAGIC[0] &&
      buffer[i + 1] === MAGIC[1] &&
      buffer[i + 2] === MAGIC[2] &&
      buffer[i + 3] === MAGIC[3] &&
      buffer[i + 4] === MAGIC[4]
    ) {
      return i
    }
  }
  return -1
}

export function partialMagic(buffer: Uint8Array, end: number): boolean {
  const start = Math.max(1, end - MAGIC.length + 1)
  const stop = Math.min(end, buffer.length)
  for (let at = start; at < stop; at++) {
    const remaining = buffer.length - at
    if (remaining < MAGIC.length && startsWithMagicPrefix(buffer, at, remaining)) {
      return true
    }
  }
  return false
}

export function resume(buffer: Uint8Array, end: number): number {
  const limit = Math.min(buffer.length, end + MAGIC.length - 1)
  const later = findMagic(buffer, 1, limit)
  return later < 0 ? end : later
}

export function cutShort(buffer: Uint8Array): number | null {
  let at = 1
  while ((at = findMagic(buffer, at)) > 0) {
    if (scan(buffer.subarray(at), true).kind === 'frame') {
      return at
    }
    at++
  }
  return null
}

export function scan(buffer: Uint8Array, nested = false): ScanResult {
  const headLen = Math.min(buffer.length, MAGIC.length)
  if (!startsWithMagicPrefix(buffer, 0, headLen)) {
    return { kind: 'skip', size: 1, frame: null, error: null }
  }
  if (buffer.length < HEADER_SIZE) {
    return { kind: 'more', size: 0, frame: null, error: null }
  }
  const view = new DataView(buffer.buffer, buffer.byteOffset, buffer.byteLength)
  const version = view.getUint8(5)
  const form = view.getUint8(6)
  const flags = view.getUint8(7)
  const width = view.getUint16(8, true)
  const height = view.getUint16(10, true)
  const frame = view.getUint32(12, true)
  const copyUs = view.getUint32(16, true)
  const size = view.getUint32(20, true)
  const maxBytes = 2 * width * height
  if (
    version !== VERSION ||
    (form !== RAW && form !== RUNS) ||
    width <= 0 ||
    width > MAX_SIDE ||
    height <= 0 ||
    height > MAX_SIDE ||
    size > maxBytes ||
    (form === RAW && size !== maxBytes)
  ) {
    return { kind: 'skip', size: 1, frame: null, error: null }
  }
  const end = HEADER_SIZE + size + CRC_SIZE
  if (buffer.length < end) {
    const later = nested ? null : cutShort(buffer)
    if (later === null) {
      return { kind: 'more', size: 0, frame: null, error: null }
    }
    return {
      kind: 'bad',
      size: later,
      frame: null,
      error: `frame ${frame} was cut short`,
    }
  }
  const expectedCrc = view.getUint32(HEADER_SIZE + size, true)
  const computedCrc = crc32(buffer, MAGIC.length, HEADER_SIZE + size)
  if (computedCrc !== expectedCrc) {
    const nextAt = resume(buffer, end)
    if (nextAt === end && partialMagic(buffer, end)) {
      return { kind: 'more', size: 0, frame: null, error: null }
    }
    return {
      kind: 'bad',
      size: nextAt,
      frame: null,
      error: `CRC mismatch on frame ${frame}`,
    }
  }
  const payload = buffer.subarray(HEADER_SIZE, HEADER_SIZE + size)
  let pixels: Uint16Array
  try {
    if (form === RAW) {
      pixels = new Uint16Array(width * height)
      const pView = new DataView(payload.buffer, payload.byteOffset, payload.byteLength)
      for (let i = 0; i < pixels.length; i++) {
        pixels[i] = pView.getUint16(i * 2, true)
      }
    } else {
      pixels = decodeRuns(payload, width * height)
    }
  } catch (error) {
    return {
      kind: 'bad',
      size: resume(buffer, end),
      frame: null,
      error: `frame ${frame}: ${(error as Error).message}`,
    }
  }
  return {
    kind: 'frame',
    size: end,
    frame: {
      width,
      height,
      frame,
      flags,
      format: form,
      formatName: form === RUNS ? 'runs' : 'raw',
      pattern: Boolean(flags & PATTERN),
      copyUs,
      wireBytes: end,
      pixels,
    },
    error: null,
  }
}
