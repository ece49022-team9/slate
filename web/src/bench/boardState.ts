import type { ScreenFrame } from './screenFrame.ts'

export const STATE_NAMES: Record<number, BoardMode> = {
  0: 'idle',
  1: 'listening',
  2: 'muted',
  3: 'transcribing',
  4: 'responding',
  5: 'error',
}

export type BoardMode = 'idle' | 'listening' | 'muted' | 'transcribing' | 'responding' | 'error'

export type LogCategory = 'state' | 'cloud' | 'screen' | 'mic' | 'pcb' | 'error' | 'bench' | 'other'

export type LogEntry = {
  id: number
  at: number
  line: string
  category: LogCategory
}

export type OutcomeInfo = {
  kind: string
  turnId: string
  why: string
  at: number
}

export type ApprovalInfo = {
  state: 'none' | 'pending' | 'approved' | 'declined' | 'cleared' | 'moot'
  requestId: string
  command: string
  at: number
}

export type ScreenMeta = {
  frame: number
  width: number
  height: number
  formatName: 'raw' | 'runs'
  pattern: boolean
  wireBytes: number
  copyUs: number
  roundTripMs: number | null
  deviceEncodeUs: number | null
  deviceWriteUs: number | null
  at: number
}

export type BoardSnapshot = {
  state: BoardMode
  live: boolean
  cloud: 'unknown' | 'connected' | 'disconnected'
  net: {
    state: 'unknown' | 'up' | 'down' | 'joining'
    ip: string | null
    rssi: number | null
    ssid: string | null
    reason: number | null
  }
  orb: {
    color: string
    radius: number
    text: string
    custom: boolean
  }
  mic: {
    rms: number
    peak: number
    samples: number
    streaming: boolean
    audioFrames: number
    audioBytes: number
    lastAt: number | null
  }
  display: {
    fps: number | null
    lastDetail: string
    lastCard: string
    colorBars: boolean
  }
  outcome: OutcomeInfo | null
  approval: ApprovalInfo
  lastTranscript: string
  lastReply: string
  lastTool: string
  lastError: string
  lastDelivery: string
  screen: ScreenMeta | null
  screenErrors: number
  lastLineAt: number | null
}

const NET_UP_RE = /^slate\.net: up (\S+)(?: rssi=(-?\d+))?(?: dBm)?(?: ssid=(.+))?/
const NET_DOWN_RE = /reason=(\d+)/
const MIC_RE = /slate\.mic: (\d+) samples,?\s+rms=([\d.]+)(?:,?\s+peak=(\d+))?/
const FPS_RE = /slate\.oled: \d+ frames in \d+ ms \(([\d.]+) fps\)/
const SCREEN_REPORT_RE =
  /slate\.screen: frame (\d+) sent (\d+) bytes \((\w+)\) in (\d+) us; copy (\d+) us, encode (\d+) us/
const APPROVAL_PENDING_RE =
  /^slate\.approval: pending (\S+) until answered or cleared:\s*(.*)$/

export function categorizeLine(line: string): LogCategory {
  if (line.includes('ERROR') || line.includes('.error:') || line.startsWith('slate.device.rejected:')) {
    return 'error'
  }
  if (line.startsWith('bench:')) return 'bench'
  if (line.startsWith('slate.state:') || line.startsWith('slate.outcome:') || line.startsWith('slate.device:')) {
    return 'state'
  }
  if (
    line.startsWith('slate.cloud') ||
    line.startsWith('slate.net:') ||
    line.startsWith('slate.transcript:') ||
    line.startsWith('slate.reply') ||
    line.startsWith('slate.delivery:') ||
    line.startsWith('slate.approval:') ||
    line.startsWith('slate.live')
  ) {
    return 'cloud'
  }
  if (line.startsWith('slate.screen:') || line.startsWith('slate.display') || line.startsWith('slate.oled:')) {
    return 'screen'
  }
  if (line.startsWith('slate.mic') || line.startsWith('slate.audio:') || line.startsWith('slate.pdm:')) {
    return 'mic'
  }
  if (line.startsWith('slate.boot:') || line.startsWith('slate.mcu:') || line.startsWith('slate.speaker:')) {
    return 'pcb'
  }
  return 'other'
}

export function initialBoardSnapshot(): BoardSnapshot {
  return {
    state: 'idle',
    live: false,
    cloud: 'unknown',
    net: { state: 'unknown', ip: null, rssi: null, ssid: null, reason: null },
    orb: { color: '#34d399', radius: 24, text: '', custom: false },
    mic: { rms: 0, peak: 0, samples: 0, streaming: false, audioFrames: 0, audioBytes: 0, lastAt: null },
    display: { fps: null, lastDetail: '', lastCard: '', colorBars: false },
    outcome: null,
    approval: { state: 'none', requestId: '', command: '', at: 0 },
    lastTranscript: '',
    lastReply: '',
    lastTool: '',
    lastError: '',
    lastDelivery: '',
    screen: null,
    screenErrors: 0,
    lastLineAt: null,
  }
}

export function applySerialLine(state: BoardSnapshot, line: string, now = Date.now()): BoardSnapshot {
  const next: BoardSnapshot = {
    ...state,
    net: { ...state.net },
    orb: { ...state.orb },
    mic: { ...state.mic },
    display: { ...state.display },
    approval: { ...state.approval },
    lastLineAt: now,
  }

  if (line.startsWith('slate.state: ')) {
    const code = Number(line.slice(13).trim())
    if (Number.isInteger(code) && code in STATE_NAMES) {
      next.state = STATE_NAMES[code]
      if (next.state === 'idle' || next.state === 'muted') {
        next.mic.rms = 0
      }
    }
    return next
  }

  if (line.startsWith('slate.net: up')) {
    const match = NET_UP_RE.exec(line)
    next.net = {
      state: 'up',
      ip: match?.[1] ?? next.net.ip,
      rssi: match?.[2] ? Number(match[2]) : next.net.rssi,
      ssid: match?.[3]?.trim() ?? next.net.ssid,
      reason: null,
    }
    return next
  }

  if (line.startsWith('slate.net: down')) {
    const match = NET_DOWN_RE.exec(line)
    next.net = {
      state: 'down',
      ip: null,
      rssi: null,
      ssid: next.net.ssid,
      reason: match ? Number(match[1]) : null,
    }
    next.cloud = 'disconnected'
    return next
  }

  if (line.startsWith('slate.net: joining ')) {
    next.net = {
      state: 'joining',
      ip: null,
      rssi: null,
      ssid: line.slice(19).trim() || next.net.ssid,
      reason: null,
    }
    return next
  }

  if (line.startsWith('slate.cloud: connected')) {
    next.cloud = 'connected'
    if (next.net.state === 'unknown') next.net.state = 'up'
    next.lastError = ''
    return next
  }

  if (line.startsWith('slate.cloud: disconnected')) {
    next.cloud = 'disconnected'
    next.live = false
    return next
  }

  if (line.startsWith('slate.cloud.error: ')) {
    next.lastError = line.slice(19).trim()
    return next
  }

  if (line.startsWith('slate.transcript: ')) {
    next.cloud = 'connected'
    next.lastTranscript = line.slice(18).trim()
    return next
  }

  if (line.startsWith('slate.reply: ')) {
    next.cloud = 'connected'
    next.lastReply = line.slice(13).trim()
    return next
  }

  if (line.startsWith('slate.cloud.tool: ')) {
    next.cloud = 'connected'
    next.lastTool = line.slice(18).trim()
    return next
  }

  if (line.startsWith('slate.delivery: ')) {
    next.lastDelivery = line.slice(16).trim()
    return next
  }

  if (line.startsWith('slate.outcome: ')) {
    const body = line.slice(15).trim()
    if (!body.startsWith('ignored')) {
      const [kind = '', turnId = '', ...rest] = body.split(/\s+/)
      next.outcome = { kind, turnId, why: rest.join(' '), at: now }
    }
    return next
  }

  if (line.startsWith('slate.approval: ')) {
    const pendingMatch = APPROVAL_PENDING_RE.exec(line)
    if (pendingMatch) {
      next.approval = {
        state: 'pending',
        requestId: pendingMatch[1],
        command: pendingMatch[2] || '',
        at: now,
      }
      return next
    }
    const body = line.slice(16).trim()
    if (body.startsWith('approved ')) {
      next.approval = { ...next.approval, state: 'approved', requestId: body.slice(9).trim(), at: now }
    } else if (body.startsWith('declined ')) {
      next.approval = { ...next.approval, state: 'declined', requestId: body.slice(9).trim(), at: now }
    } else if (body.startsWith('cleared')) {
      next.approval = { ...next.approval, state: 'cleared', at: now }
    } else if (body.startsWith('moot ')) {
      next.approval = { ...next.approval, state: 'moot', at: now }
    }
    return next
  }

  if (line.startsWith('slate.live: started') || line.startsWith('slate.live: requested')) {
    next.live = true
    return next
  }

  if (line.startsWith('slate.live: hangup') || line.startsWith('slate.live: ended')) {
    next.live = false
    return next
  }

  if (line.startsWith('slate.audio: ')) {
    next.mic.streaming = line.slice(13).trim() === 'streaming'
    return next
  }

  if (line.startsWith('slate.mic: ')) {
    const match = MIC_RE.exec(line)
    if (match) {
      next.mic.samples = Number(match[1])
      next.mic.rms = Number(match[2])
      next.mic.peak = match[3] ? Number(match[3]) : next.mic.peak
      next.mic.lastAt = now
    }
    return next
  }

  if (line.startsWith('slate.display: cleared')) {
    next.orb.custom = false
    next.orb.text = ''
    next.display.lastDetail = ''
    next.display.lastCard = ''
    return next
  }

  if (line.startsWith('slate.display: color bars on')) {
    next.display.colorBars = true
    return next
  }

  if (line.startsWith('slate.display: color bars off')) {
    next.display.colorBars = false
    return next
  }

  if (line.startsWith('slate.display.detail: ')) {
    next.display.lastDetail = line.slice(22).trim()
    next.orb.text = next.display.lastDetail
    return next
  }

  if (line.startsWith('slate.display: card ')) {
    next.display.lastCard = line.slice(20).trim()
    return next
  }

  if (line.startsWith('slate.oled: ')) {
    const match = FPS_RE.exec(line)
    if (match) next.display.fps = Number(match[1])
    return next
  }

  if (line.startsWith('slate.screen: frame ')) {
    const match = SCREEN_REPORT_RE.exec(line)
    if (match && next.screen && next.screen.frame === Number(match[1])) {
      next.screen = {
        ...next.screen,
        deviceWriteUs: Number(match[4]),
        copyUs: Number(match[5]),
        deviceEncodeUs: Number(match[6]),
      }
    }
    return next
  }

  if (line.startsWith('slate.device:')) {
    const space = line.indexOf(' ')
    if (space > 0) {
      try {
        const receipt = JSON.parse(line.slice(space + 1)) as Record<string, unknown>
        if (!receipt.error) {
          if (typeof receipt.state === 'number' && receipt.state in STATE_NAMES) {
            next.state = STATE_NAMES[receipt.state]
          }
          if (typeof receipt.color === 'string') next.orb.color = receipt.color
          if (typeof receipt.radius === 'number') next.orb.radius = receipt.radius
          if (typeof receipt.custom === 'boolean') next.orb.custom = receipt.custom
          if (typeof receipt.text === 'string') next.orb.text = receipt.text
          if (typeof receipt.network === 'boolean') {
            next.net.state = receipt.network ? 'up' : 'down'
            if (typeof receipt.rssi === 'number') next.net.rssi = receipt.rssi
          }
          if (typeof receipt.cloud === 'boolean') {
            next.cloud = receipt.cloud ? 'connected' : 'disconnected'
          }
        }
      } catch {
        return next
      }
    }
    return next
  }

  return next
}

export function applyScreenFrame(
  state: BoardSnapshot,
  frame: ScreenFrame,
  roundTripMs: number | null,
  now = Date.now(),
): BoardSnapshot {
  return {
    ...state,
    display: { ...state.display, colorBars: frame.pattern },
    screen: {
      frame: frame.frame,
      width: frame.width,
      height: frame.height,
      formatName: frame.formatName,
      pattern: frame.pattern,
      wireBytes: frame.wireBytes,
      copyUs: frame.copyUs,
      roundTripMs,
      deviceEncodeUs: null,
      deviceWriteUs: null,
      at: now,
    },
  }
}
