import { judgeAmp, judgeDisplay, judgeMic, judgeMcu, type PcbItemResult } from './pcbChecks.ts'
import type { ScreenFrame } from './screenFrame.ts'
import type { SerialLink } from './serialLink.ts'

export type CheckId =
  | 'voice-weather'
  | 'wifi-cut'
  | 'approval'
  | 'background-replay'
  | 'mute-mic'
  | 'pcb-bringup'

export type CheckStatus = 'idle' | 'running' | 'pass' | 'fail'

export type CheckSnapshot = {
  label: string
  frame: ScreenFrame
  dataUrl?: string
}

export type CheckPromptAction = {
  id: string
  label: string
  solid?: boolean
}

export type CheckResult = {
  id: CheckId
  status: CheckStatus
  summary: string
  step: string
  evidence: string[]
  snapshots: CheckSnapshot[]
  pcbItems?: PcbItemResult[]
  prompt?: {
    message: string
    actions: CheckPromptAction[]
  }
  startedAt: number | null
  finishedAt: number | null
}

export type CheckDefinition = {
  id: CheckId
  title: string
  requirement: string
  description: string
  needsCloud: boolean
}

export const CHECKS: CheckDefinition[] = [
  {
    id: 'voice-weather',
    title: 'Voice turn (weather on screen)',
    requirement: 'Req 1.2',
    description: 'Opens the mic, runs a weather voice turn, verifies completed outcome and a real pixel update on the 240x320 screen.',
    needsCloud: true,
  },
  {
    id: 'wifi-cut',
    title: 'Wi-Fi cut mid-answer',
    requirement: 'Req 2.3',
    description: 'Cuts Wi-Fi mid-turn via !net scan (auto-rejoins), proves screen latches interrupted and never flips to completed.',
    needsCloud: true,
  },
  {
    id: 'approval',
    title: 'Approval held and answered',
    requirement: 'Req 1.5 / 16',
    description: 'Waits for a pending approval on the board, proves it stays held on screen, answers it, and confirms resolution.',
    needsCloud: true,
  },
  {
    id: 'background-replay',
    title: 'Background task replay after reconnect',
    requirement: 'Req 1.1 / 1.4',
    description: 'Starts a background task, disconnects Wi-Fi, reconnects, and proves the finished result replays with a played receipt.',
    needsCloud: true,
  },
  {
    id: 'mute-mic',
    title: 'Mute stops the mic',
    requirement: 'Req S2 / 6',
    description: 'Streams live serial mic audio, switches to mute (2), and proves zero audio frames and zero mic reports arrive while muted.',
    needsCloud: false,
  },
  {
    id: 'pcb-bringup',
    title: 'PCB bring-up checks',
    requirement: 'Hardware',
    description: 'Checks status receipt, 240x320 screen frame, ST7789 frame rate, PDM mic slot and live samples, MAX98357A SD_MODE, and MCU report.',
    needsCloud: false,
  },
]

export type CloudConfig = {
  url: string
  token: string
}

export type CheckTiming = {
  speakWindowMs?: number
  muteObserveMs?: number
  muteDrainMs?: number
  turnTimeoutMs?: number
  reconnectTimeoutMs?: number
  approvalHoldMs?: number
  screenTimeoutMs?: number
  micProbeMs?: number
  fpsWaitMs?: number
}

export type CheckContext = {
  link: SerialLink
  lines: () => string[]
  audioCount: () => { frames: number; bytes: number }
  sendControl?: (message: Record<string, unknown>) => Promise<void>
  cloud?: CloudConfig
  signal: AbortSignal
  update: (patch: Partial<CheckResult>) => void
  waitAction: (message: string, actions: CheckPromptAction[], autoActionId?: string, autoMs?: number) => Promise<string>
  renderSnapshot?: (frame: ScreenFrame) => string | undefined
  includeSpeakerTone?: boolean
  timing?: CheckTiming
}

function sleep(ms: number, signal: AbortSignal): Promise<void> {
  if (signal.aborted) return Promise.reject(new Error('Check cancelled'))
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort)
      resolve()
    }, ms)
    const onAbort = () => {
      clearTimeout(timer)
      reject(new Error('Check cancelled'))
    }
    signal.addEventListener('abort', onAbort, { once: true })
  })
}

async function waitForLine(
  link: SerialLink,
  match: string | RegExp | ((line: string) => boolean),
  timeoutMs: number,
  signal: AbortSignal,
): Promise<string> {
  if (signal.aborted) throw new Error('Check cancelled')
  return await new Promise<string>((resolve, reject) => {
    const onAbort = () => reject(new Error('Check cancelled'))
    signal.addEventListener('abort', onAbort, { once: true })
    link
      .waitFor(match, timeoutMs)
      .then(line => {
        signal.removeEventListener('abort', onAbort)
        resolve(line)
      })
      .catch(error => {
        signal.removeEventListener('abort', onAbort)
        reject(error)
      })
  })
}

async function sendAndWait(
  ctx: CheckContext,
  text: string,
  match: string | RegExp | ((line: string) => boolean),
  timeoutMs: number,
): Promise<string> {
  const waiting = waitForLine(ctx.link, match, timeoutMs, ctx.signal)
  await ctx.link.type(text)
  return await waiting
}

async function grabScreen(
  ctx: CheckContext,
  label: string,
  timeoutMs: number,
): Promise<CheckSnapshot | null> {
  try {
    const waiting = ctx.link.nextScreen(timeoutMs)
    await ctx.link.requestScreen()
    const frame = await waiting
    return { label, frame, dataUrl: ctx.renderSnapshot?.(frame) }
  } catch {
    return null
  }
}

export function pixelsDiffer(a: ScreenFrame, b: ScreenFrame): number {
  const count = Math.min(a.pixels.length, b.pixels.length)
  let changed = Math.abs(a.pixels.length - b.pixels.length)
  for (let i = 0; i < count; i++) {
    if (a.pixels[i] !== b.pixels[i]) changed++
  }
  return changed
}

function randomHex32(): string {
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  return [...bytes].map(b => b.toString(16).padStart(2, '0')).join('')
}

async function probeStatus(ctx: CheckContext, timeoutMs = 4000): Promise<Record<string, unknown> | null> {
  const reqId = randomHex32()
  const waiting = waitForLine(ctx.link, `slate.device:${reqId}`, timeoutMs, ctx.signal)
  await ctx.link.type(`@${reqId} status\n`)
  try {
    const line = await waiting
    const space = line.indexOf(' ')
    if (space < 0) return null
    return JSON.parse(line.slice(space + 1)) as Record<string, unknown>
  } catch {
    return null
  }
}

async function fetchCloudTasks(cloud?: CloudConfig): Promise<Record<string, unknown> | null> {
  if (!cloud?.url || !cloud?.token) return null
  try {
    const base = cloud.url.replace(/\/+$/, '')
    const response = await fetch(`${base}/api/tasks`, {
      headers: { Authorization: `Bearer ${cloud.token}` },
    })
    if (!response.ok) return null
    return (await response.json()) as Record<string, unknown>
  } catch {
    return null
  }
}

export async function runCheck(id: CheckId, ctx: CheckContext): Promise<CheckResult> {
  const startedAt = Date.now()
  const base: CheckResult = {
    id,
    status: 'running',
    summary: '',
    step: 'Starting',
    evidence: [],
    snapshots: [],
    startedAt,
    finishedAt: null,
  }
  ctx.update(base)
  try {
    let result: CheckResult
    if (id === 'mute-mic') result = await runMuteCheck(ctx, startedAt)
    else if (id === 'pcb-bringup') result = await runPcbCheck(ctx, startedAt)
    else if (id === 'voice-weather') result = await runVoiceWeatherCheck(ctx, startedAt)
    else if (id === 'wifi-cut') result = await runWifiCutCheck(ctx, startedAt)
    else if (id === 'approval') result = await runApprovalCheck(ctx, startedAt)
    else result = await runBackgroundReplayCheck(ctx, startedAt)
    ctx.update({ ...result, prompt: undefined, finishedAt: Date.now() })
    return { ...result, prompt: undefined, finishedAt: Date.now() }
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    const failed: CheckResult = {
      ...base,
      status: 'fail',
      step: 'Stopped',
      summary: message,
      evidence: [...base.evidence, `Error: ${message}`],
      prompt: undefined,
      finishedAt: Date.now(),
    }
    ctx.update(failed)
    return failed
  }
}

async function runMuteCheck(ctx: CheckContext, startedAt: number): Promise<CheckResult> {
  const t = {
    muteDrainMs: ctx.timing?.muteDrainMs ?? 250,
    muteObserveMs: ctx.timing?.muteObserveMs ?? 1500,
    screenTimeoutMs: ctx.timing?.screenTimeoutMs ?? 3000,
  }
  const evidence: string[] = []
  const snapshots: CheckSnapshot[] = []
  const markLine = ctx.lines().length

  ctx.update({ step: 'Opening mic and serial audio stream' })
  await sendAndWait(ctx, '1', 'slate.state: 1', 4000)
  await sendAndWait(ctx, 'a', 'slate.audio: streaming', 4000)

  const beforeStart = ctx.audioCount()
  const deadline = Date.now() + 2500
  while (Date.now() < deadline) {
    const now = ctx.audioCount()
    if (now.frames - beforeStart.frames >= 2) break
    await sleep(60, ctx.signal)
  }
  const activeDelta = {
    frames: ctx.audioCount().frames - beforeStart.frames,
    bytes: ctx.audioCount().bytes - beforeStart.bytes,
  }
  const activeMicLines = ctx.lines().slice(markLine).filter(l => l.startsWith('slate.mic:'))
  evidence.push(
    `Listening: ${activeDelta.frames} audio frames (${activeDelta.bytes} bytes), ${activeMicLines.length} mic meter lines`,
  )

  ctx.update({ step: 'Switching board to muted (2)', evidence: [...evidence] })
  const muteLine = await sendAndWait(ctx, '2', 'slate.state: 2', 4000)
  evidence.push(`Muted: ${muteLine}`)

  await sleep(t.muteDrainMs, ctx.signal)
  const mutedLineMark = ctx.lines().length
  const mutedAudioStart = ctx.audioCount()

  ctx.update({ step: 'Capturing muted screen and verifying zero audio', evidence: [...evidence] })
  const mutedSnap = await grabScreen(ctx, 'Muted screen', t.screenTimeoutMs)
  if (mutedSnap) snapshots.push(mutedSnap)

  await sleep(t.muteObserveMs, ctx.signal)
  const mutedFrames = ctx.audioCount().frames - mutedAudioStart.frames
  const mutedBytes = ctx.audioCount().bytes - mutedAudioStart.bytes
  const mutedMicLines = ctx.lines().slice(mutedLineMark).filter(l => l.startsWith('slate.mic:'))
  evidence.push(
    `While muted (${t.muteObserveMs} ms): ${mutedFrames} audio frames (${mutedBytes} bytes), ${mutedMicLines.length} mic meter lines`,
  )

  ctx.update({ step: 'Restoring idle state', evidence: [...evidence], snapshots: [...snapshots] })
  await sendAndWait(ctx, 'x', 'slate.audio: off', 3000).catch(() => '')
  await sendAndWait(ctx, '0', 'slate.state: 0', 3000).catch(() => '')

  const streamedBefore = activeDelta.frames > 0 || activeMicLines.length > 0
  const quietWhileMuted = mutedFrames === 0 && mutedMicLines.length === 0
  const ok = streamedBefore && quietWhileMuted
  return {
    id: 'mute-mic',
    status: ok ? 'pass' : 'fail',
    step: ok ? 'Passed' : 'Failed',
    summary: ok
      ? `Mic streamed ${activeDelta.frames} frames while listening, then 0 frames over ${t.muteObserveMs} ms while muted.`
      : !streamedBefore
        ? 'No mic audio arrived while listening, so mute cutoff could not be proven.'
        : `Mic leaked ${mutedFrames} audio frames and ${mutedMicLines.length} meter lines while muted.`,
    evidence,
    snapshots,
    startedAt,
    finishedAt: null,
  }
}

async function runPcbCheck(ctx: CheckContext, startedAt: number): Promise<CheckResult> {
  const t = {
    screenTimeoutMs: ctx.timing?.screenTimeoutMs ?? 3000,
    micProbeMs: ctx.timing?.micProbeMs ?? 1200,
    fpsWaitMs: ctx.timing?.fpsWaitMs ?? 2500,
  }
  const evidence: string[] = []
  const snapshots: CheckSnapshot[] = []
  const items: PcbItemResult[] = []

  ctx.update({ step: 'Probing board status receipt' })
  const receipt = await probeStatus(ctx, 3500)
  if (receipt && !receipt.error) {
    items.push({
      name: 'Serial & status receipt',
      status: 'pass',
      detail: `state=${String(receipt.state)} orb=${String(receipt.color)} r=${String(receipt.radius)} cloud=${String(receipt.cloud ?? 'n/a')}`,
    })
    evidence.push(`Status receipt ok: state=${String(receipt.state)}, color=${String(receipt.color)}`)
  } else {
    items.push({
      name: 'Serial & status receipt',
      status: 'fail',
      detail: 'No valid JSON receipt answered @<id> status (bring-up image does not implement @ status).',
    })
  }

  ctx.update({ step: 'Capturing 240x320 screen frame', evidence: [...evidence], pcbItems: [...items] })
  const screenSnap = await grabScreen(ctx, 'Live TFT frame', t.screenTimeoutMs)
  if (screenSnap) {
    snapshots.push(screenSnap)
    const portrait = screenSnap.frame.width === 240 && screenSnap.frame.height === 320
    items.push({
      name: 'Screen mirror frame',
      status: portrait ? 'pass' : 'fail',
      detail: `Frame #${screenSnap.frame.frame}: ${screenSnap.frame.width}x${screenSnap.frame.height} ${screenSnap.frame.formatName}, ${screenSnap.frame.wireBytes} B, CRC valid`,
    })
    evidence.push(
      `Screen frame #${screenSnap.frame.frame}: ${screenSnap.frame.width}x${screenSnap.frame.height} (${screenSnap.frame.wireBytes} B)`,
    )
  } else {
    items.push({
      name: 'Screen mirror frame',
      status: 'fail',
      detail: 'Board did not answer serial key v with a framed screen dump.',
    })
  }

  if (!ctx.lines().some(line => line.startsWith('slate.oled:'))) {
    ctx.update({ step: 'Waiting for display frame rate report', evidence: [...evidence], pcbItems: [...items] })
    await waitForLine(ctx.link, 'slate.oled:', t.fpsWaitMs, ctx.signal).catch(() => '')
  }

  ctx.update({ step: 'Probing live PDM microphone samples', evidence: [...evidence], pcbItems: [...items] })
  const micStartIdx = ctx.lines().length
  await sendAndWait(ctx, '1', 'slate.state: 1', 3000).catch(() => '')
  await sleep(t.micProbeMs, ctx.signal)
  await sendAndWait(ctx, '0', 'slate.state: 0', 3000).catch(() => '')
  const micLines = ctx.lines().slice(micStartIdx).filter(l => l.startsWith('slate.mic:'))
  if (micLines.length) {
    evidence.push(micLines[micLines.length - 1])
    items.push({
      name: 'Live PDM capture',
      status: 'pass',
      detail: micLines[micLines.length - 1],
    })
  } else {
    items.push({
      name: 'Live PDM capture',
      status: 'fail',
      detail: 'No slate.mic sample report arrived during listening window.',
    })
  }

  if (ctx.includeSpeakerTone) {
    ctx.update({ step: 'Triggering 440 Hz board speaker test tone (t)' })
    const toneIdx = ctx.lines().length
    await ctx.link.type('t')
    await sleep(700, ctx.signal)
    const toneErrors = ctx.lines()
      .slice(toneIdx)
      .filter(l => l.startsWith('slate.speaker:') && (l.includes('could not') || l.includes('incomplete') || l.includes('ERROR')))
    items.push({
      name: 'Speaker test tone',
      status: toneErrors.length ? 'fail' : 'pass',
      detail: toneErrors.length ? toneErrors[0] : 'Sent t; no speaker driver errors reported.',
      confirm: toneErrors.length ? undefined : 'Confirm you heard a 440 Hz tone from the board speaker.',
    })
  }

  const allLines = ctx.lines()
  const displayJudge = judgeDisplay(allLines)
  const micBootJudge = judgeMic(allLines)
  const ampJudge = judgeAmp(allLines)
  const mcuJudge = judgeMcu(allLines)
  items.push(displayJudge, micBootJudge, ampJudge)
  if (mcuJudge.status !== 'skip') items.push(mcuJudge)

  const failed = items.filter(item => item.status === 'fail')
  const passed = items.filter(item => item.status === 'pass')
  const skipped = items.filter(item => item.status === 'skip')
  const ok = failed.length === 0 && passed.length > 0
  return {
    id: 'pcb-bringup',
    status: ok ? 'pass' : 'fail',
    step: ok ? 'Passed' : 'Failed',
    summary: ok
      ? `${passed.length} checks passed${skipped.length ? `, ${skipped.length} boot-only checks skipped (press RST to capture boot log)` : ''}.`
      : `${failed.length} failed (${failed.map(item => item.name).join(', ')}).`,
    evidence,
    snapshots,
    pcbItems: items,
    startedAt,
    finishedAt: null,
  }
}

async function runVoiceWeatherCheck(ctx: CheckContext, startedAt: number): Promise<CheckResult> {
  const t = {
    speakWindowMs: ctx.timing?.speakWindowMs ?? 6000,
    turnTimeoutMs: ctx.timing?.turnTimeoutMs ?? 45000,
    screenTimeoutMs: ctx.timing?.screenTimeoutMs ?? 3500,
  }
  const evidence: string[] = []
  const snapshots: CheckSnapshot[] = []

  ctx.update({ step: 'Checking cloud link and clearing screen' })
  const status = await probeStatus(ctx, 3500)
  if (status && status.cloud === false) {
    throw new Error('Board reports cloud disconnected. Connect Wi-Fi and cloud before running a voice turn.')
  }
  await sendAndWait(ctx, 'z', 'slate.display: cleared', 3000).catch(() => '')
  const beforeSnap = await grabScreen(ctx, 'Before turn', t.screenTimeoutMs)
  if (beforeSnap) snapshots.push(beforeSnap)

  const startIndex = ctx.lines().length
  ctx.update({ step: 'Listening for weather question', snapshots: [...snapshots] })
  await sendAndWait(ctx, '1', 'slate.state: 1', 4000)

  const action = await ctx.waitAction(
    'Ask Slate: "What is the weather in San Francisco?" then click Send now.',
    [
      { id: 'send', label: 'Send now (3)', solid: true },
      { id: 'cancel', label: 'Cancel (0)' },
    ],
    'send',
    t.speakWindowMs,
  )
  if (action === 'cancel') {
    await ctx.link.type('0')
    throw new Error('Voice turn cancelled.')
  }

  ctx.update({ step: 'Transcribing and waiting for reply + screen update' })
  await ctx.link.type('3')

  const deadline = Date.now() + t.turnTimeoutMs
  let transcript = ''
  let reply = ''
  let outcome = ''
  let screenLine = ''
  let cloudError = ''
  let idleSeen = false
  let cursor = startIndex

  while (Date.now() < deadline) {
    const fresh = ctx.lines().slice(cursor)
    cursor += fresh.length
    for (const line of fresh) {
      if (line.startsWith('slate.transcript: ')) {
        transcript = line.slice(18).trim()
        evidence.push(`Transcript: ${transcript}`)
      } else if (line.startsWith('slate.reply: ')) {
        reply = line.slice(13).trim()
        evidence.push(`Reply: ${reply}`)
      } else if (line.startsWith('slate.display.detail: ') || line.startsWith('slate.display: card ')) {
        screenLine = line
        evidence.push(line)
      } else if (line.startsWith('slate.outcome: ') && !line.startsWith('slate.outcome: ignored')) {
        outcome = line
        evidence.push(line)
      } else if (line.startsWith('slate.cloud.error: ')) {
        cloudError = line.slice(19).trim()
        evidence.push(line)
      } else if (line === 'slate.state: 0' && (reply || outcome || cloudError)) {
        idleSeen = true
      }
    }
    ctx.update({ evidence: [...evidence] })
    if (cloudError) break
    if (outcome && reply && idleSeen) break
    await sleep(120, ctx.signal)
  }

  const afterSnap = await grabScreen(ctx, 'After weather reply', t.screenTimeoutMs)
  if (afterSnap) snapshots.push(afterSnap)
  let changedPixels = 0
  if (beforeSnap && afterSnap) {
    changedPixels = pixelsDiffer(beforeSnap.frame, afterSnap.frame)
    evidence.push(`Screen changed by ${changedPixels} pixels`)
  }

  const completed = outcome.startsWith('slate.outcome: completed')
  const screenUpdated = Boolean(screenLine) || changedPixels > 0
  const ok = Boolean(transcript) && Boolean(reply) && completed && screenUpdated && !cloudError
  return {
    id: 'voice-weather',
    status: ok ? 'pass' : 'fail',
    step: ok ? 'Passed' : 'Failed',
    summary: ok
      ? `Turn completed ("${transcript}") and updated the screen (${changedPixels} pixels changed).`
      : cloudError
        ? `Cloud error: ${cloudError}`
        : `Missing required proof (transcript=${Boolean(transcript)}, reply=${Boolean(reply)}, completed=${completed}, screen=${screenUpdated}).`,
    evidence,
    snapshots,
    startedAt,
    finishedAt: null,
  }
}

async function runWifiCutCheck(ctx: CheckContext, startedAt: number): Promise<CheckResult> {
  const t = {
    speakWindowMs: ctx.timing?.speakWindowMs ?? 5000,
    turnTimeoutMs: ctx.timing?.turnTimeoutMs ?? 30000,
    reconnectTimeoutMs: ctx.timing?.reconnectTimeoutMs ?? 25000,
    screenTimeoutMs: ctx.timing?.screenTimeoutMs ?? 3500,
  }
  const evidence: string[] = []
  const snapshots: CheckSnapshot[] = []

  ctx.update({ step: 'Starting turn to interrupt mid-answer' })
  const startIndex = ctx.lines().length
  await sendAndWait(ctx, '1', 'slate.state: 1', 4000)

  const action = await ctx.waitAction(
    'Ask a multi-second question (e.g. "Count slowly to ten and describe the weather"), then click Send & cut Wi-Fi.',
    [
      { id: 'send', label: 'Send & cut Wi-Fi', solid: true },
      { id: 'cancel', label: 'Cancel' },
    ],
    'send',
    t.speakWindowMs,
  )
  if (action === 'cancel') {
    await ctx.link.type('0')
    throw new Error('Wi-Fi cut check cancelled.')
  }

  ctx.update({ step: 'Waiting for turn to reach cloud before cutting Wi-Fi' })
  await sendAndWait(
    ctx,
    '3',
    line =>
      line === 'slate.state: 3' ||
      line === 'slate.state: 4' ||
      line.startsWith('slate.transcript:') ||
      line.startsWith('slate.reply:'),
    t.turnTimeoutMs,
  )

  await sleep(300, ctx.signal)
  ctx.update({ step: 'Cutting Wi-Fi (!net scan) mid-answer' })
  if (ctx.sendControl) {
    await ctx.sendControl({ type: 'sim_cut_cloud' }).catch(() => {})
  }
  await ctx.link.type('!net scan\n')
  evidence.push('Sent !net scan to drop Wi-Fi mid-answer and auto-rejoin')

  let interruptedLine = ''
  let interruptedTurnId = ''
  let disconnectedLine = ''
  let completedForTurn = ''
  let ignoredCompletedLine = ''
  let reconnectedLine = ''
  let cursor = startIndex
  const cutDeadline = Date.now() + t.reconnectTimeoutMs
  let screenCaptured = false

  while (Date.now() < cutDeadline) {
    const fresh = ctx.lines().slice(cursor)
    cursor += fresh.length
    for (const line of fresh) {
      if (line.startsWith('slate.net: down') || line.startsWith('slate.cloud: disconnected')) {
        disconnectedLine = disconnectedLine || line
        evidence.push(line)
      } else if (line.startsWith('slate.outcome: interrupted ')) {
        interruptedLine = line
        interruptedTurnId = line.split(/\s+/)[2] ?? ''
        evidence.push(line)
      } else if (line.startsWith('slate.outcome: ignored completed for interrupted turn')) {
        ignoredCompletedLine = line
        evidence.push(line)
      } else if (line.startsWith('slate.outcome: completed ')) {
        const turn = line.split(/\s+/)[2] ?? ''
        if (!interruptedTurnId || turn === interruptedTurnId) {
          completedForTurn = line
          evidence.push(`UNEXPECTED: ${line}`)
        }
      } else if (line.startsWith('slate.cloud: connected') && disconnectedLine) {
        reconnectedLine = line
        evidence.push(line)
      }
    }
    if (interruptedLine && !screenCaptured) {
      screenCaptured = true
      ctx.update({ step: 'Capturing interrupted screen and watching reconnect', evidence: [...evidence] })
      const snap = await grabScreen(ctx, 'Interrupted screen', t.screenTimeoutMs)
      if (snap) snapshots.push(snap)
    }
    ctx.update({ evidence: [...evidence], snapshots: [...snapshots] })
    if (interruptedLine && reconnectedLine) {
      await sleep(1200, ctx.signal)
      const tail = ctx.lines().slice(cursor)
      for (const line of tail) {
        if (line.startsWith('slate.outcome: completed ')) {
          const turn = line.split(/\s+/)[2] ?? ''
          if (!interruptedTurnId || turn === interruptedTurnId) {
            completedForTurn = line
            evidence.push(`UNEXPECTED: ${line}`)
          }
        }
      }
      break
    }
    await sleep(120, ctx.signal)
  }

  if (!screenCaptured) {
    const snap = await grabScreen(ctx, 'After cut', t.screenTimeoutMs)
    if (snap) snapshots.push(snap)
  }

  const ok = Boolean(interruptedLine) && !completedForTurn
  return {
    id: 'wifi-cut',
    status: ok ? 'pass' : 'fail',
    step: ok ? 'Passed' : 'Failed',
    summary: ok
      ? `Turn ${interruptedTurnId || ''} latched interrupted on disconnect${ignoredCompletedLine ? ' and ignored late completed' : ''}; never showed completed.`
      : completedForTurn
        ? `Interrupted turn flipped to completed: ${completedForTurn}`
        : 'Never observed slate.outcome: interrupted after cutting Wi-Fi.',
    evidence,
    snapshots,
    startedAt,
    finishedAt: null,
  }
}

async function runApprovalCheck(ctx: CheckContext, startedAt: number): Promise<CheckResult> {
  const t = {
    speakWindowMs: ctx.timing?.speakWindowMs ?? 6000,
    turnTimeoutMs: ctx.timing?.turnTimeoutMs ?? 45000,
    approvalHoldMs: ctx.timing?.approvalHoldMs ?? 1500,
    screenTimeoutMs: ctx.timing?.screenTimeoutMs ?? 3500,
  }
  const evidence: string[] = []
  const snapshots: CheckSnapshot[] = []
  const startIndex = ctx.lines().length

  const alreadyPending = [...ctx.lines()]
    .reverse()
    .find(line => line.startsWith('slate.approval: pending ') || line.startsWith('slate.approval: approved ') || line.startsWith('slate.approval: declined ') || line.startsWith('slate.approval: cleared'))
  let pendingLine = alreadyPending?.startsWith('slate.approval: pending ') ? alreadyPending : ''

  if (!pendingLine) {
    ctx.update({ step: 'Triggering an action that requires approval' })
    await sendAndWait(ctx, '1', 'slate.state: 1', 4000)
    const spoken = await ctx.waitAction(
      'Ask Slate to run an action needing approval (e.g. "Run echo hello in the terminal"), then click Send now.',
      [
        { id: 'send', label: 'Send now (3)', solid: true },
        { id: 'cancel', label: 'Cancel' },
      ],
      'send',
      t.speakWindowMs,
    )
    if (spoken === 'cancel') {
      await ctx.link.type('0')
      throw new Error('Approval check cancelled.')
    }
    ctx.update({ step: 'Waiting for slate.approval: pending' })
    pendingLine = await sendAndWait(ctx, '3', 'slate.approval: pending ', t.turnTimeoutMs)
  }

  evidence.push(pendingLine)
  const requestId = pendingLine.split(/\s+/)[2] ?? ''

  ctx.update({ step: 'Capturing held approval screen', evidence: [...evidence] })
  const pendingSnap = await grabScreen(ctx, 'Pending approval', t.screenTimeoutMs)
  if (pendingSnap) snapshots.push(pendingSnap)

  await sleep(t.approvalHoldMs, ctx.signal)
  const closedEarly = ctx.lines()
    .slice(startIndex)
    .some(l => l.startsWith(`slate.approval: cleared`) || l.startsWith(`slate.approval: expired`))
  if (closedEarly) {
    return {
      id: 'approval',
      status: 'fail',
      step: 'Failed',
      summary: 'Approval closed before being answered.',
      evidence: [...evidence, 'Approval cleared unexpectedly during hold window'],
      snapshots,
      startedAt,
      finishedAt: null,
    }
  }
  evidence.push(`Approval ${requestId} stayed held for ${t.approvalHoldMs} ms with no premature expiry`)

  const decision = await ctx.waitAction(
    `Approval ${requestId} is held on the board. Approve (y), Decline (n), or press the BOOT button.`,
    [
      { id: 'approve', label: 'Approve (y)', solid: true },
      { id: 'decline', label: 'Decline (n)' },
    ],
    'approve',
    12000,
  )

  const key = decision === 'decline' ? 'n' : 'y'
  const expectedPrefix = decision === 'decline' ? 'slate.approval: declined ' : 'slate.approval: approved '
  ctx.update({ step: `Sending ${key} to answer approval`, evidence: [...evidence], snapshots: [...snapshots] })
  const answerMark = ctx.lines().length
  const answeredLine = await sendAndWait(ctx, key, expectedPrefix, 6000)
  evidence.push(answeredLine)

  ctx.update({ step: 'Waiting for post-approval outcome', evidence: [...evidence] })
  const alreadyOutcome = ctx.lines()
    .slice(answerMark)
    .find(line => line.startsWith('slate.outcome: ') && !line.startsWith('slate.outcome: ignored'))
  const outcomeLine =
    alreadyOutcome ??
    (await waitForLine(
      ctx.link,
      line => line.startsWith('slate.outcome: ') && !line.startsWith('slate.outcome: ignored'),
      t.turnTimeoutMs,
      ctx.signal,
    ).catch(() => ''))
  if (outcomeLine) evidence.push(outcomeLine)

  const afterSnap = await grabScreen(ctx, 'After approval', t.screenTimeoutMs)
  if (afterSnap) snapshots.push(afterSnap)

  const tasks = await fetchCloudTasks(ctx.cloud)
  if (tasks) evidence.push(`Cloud ledger checked (${Object.keys(tasks).join(', ')})`)

  const ok = Boolean(pendingLine) && answeredLine.includes(requestId)
  return {
    id: 'approval',
    status: ok ? 'pass' : 'fail',
    step: ok ? 'Passed' : 'Failed',
    summary: ok
      ? `Approval ${requestId} held on screen, ${decision === 'decline' ? 'declined' : 'approved'} cleanly${outcomeLine ? `, outcome: ${outcomeLine.replace('slate.outcome: ', '')}` : ''}.`
      : 'Approval did not resolve cleanly.',
    evidence,
    snapshots,
    startedAt,
    finishedAt: null,
  }
}

async function runBackgroundReplayCheck(ctx: CheckContext, startedAt: number): Promise<CheckResult> {
  const t = {
    speakWindowMs: ctx.timing?.speakWindowMs ?? 6000,
    turnTimeoutMs: ctx.timing?.turnTimeoutMs ?? 45000,
    reconnectTimeoutMs: ctx.timing?.reconnectTimeoutMs ?? 45000,
    screenTimeoutMs: ctx.timing?.screenTimeoutMs ?? 3500,
  }
  const evidence: string[] = []
  const snapshots: CheckSnapshot[] = []
  const startIndex = ctx.lines().length

  ctx.update({ step: 'Starting background task turn' })
  await sendAndWait(ctx, '1', 'slate.state: 1', 4000)
  const spoken = await ctx.waitAction(
    'Ask for a background task (e.g. "In the background, check the weather in Tokyo and tell me when done"), then click Send now.',
    [
      { id: 'send', label: 'Send now (3)', solid: true },
      { id: 'cancel', label: 'Cancel' },
    ],
    'send',
    t.speakWindowMs,
  )
  if (spoken === 'cancel') {
    await ctx.link.type('0')
    throw new Error('Background replay check cancelled.')
  }
  ctx.update({ step: 'Waiting for task acceptance reply' })
  const acceptMark = ctx.lines().length
  const acceptedReply = await sendAndWait(ctx, '3', 'slate.reply: ', t.turnTimeoutMs)
  evidence.push(`Accepted: ${acceptedReply}`)
  if (!ctx.lines().slice(acceptMark).includes('slate.state: 0')) {
    await waitForLine(ctx.link, 'slate.state: 0', 10000, ctx.signal).catch(() => '')
  }

  ctx.update({ step: 'Disconnecting Wi-Fi while background task finishes', evidence: [...evidence] })
  if (ctx.sendControl) {
    await ctx.sendControl({ type: 'sim_cut_cloud' }).catch(() => {})
  }
  await ctx.link.type('!net scan\n')
  evidence.push('Disconnected Wi-Fi via !net scan; waiting for reconnect and replay delivery')

  let sawDisconnect = false
  let sawReconnect = false
  let replayReply = ''
  let playedReceipt = ''
  let replayOutcome = ''
  let cursor = startIndex
  const deadline = Date.now() + t.reconnectTimeoutMs

  while (Date.now() < deadline) {
    const fresh = ctx.lines().slice(cursor)
    cursor += fresh.length
    for (const line of fresh) {
      if (line.startsWith('slate.cloud: disconnected') || line.startsWith('slate.net: down')) {
        if (!sawDisconnect) evidence.push(line)
        sawDisconnect = true
      } else if (sawDisconnect && line.startsWith('slate.cloud: connected')) {
        sawReconnect = true
        evidence.push(line)
      } else if (sawReconnect && line.startsWith('slate.reply: ')) {
        replayReply = line
        evidence.push(`Replay: ${line}`)
      } else if (sawReconnect && line.startsWith('slate.delivery: played ')) {
        playedReceipt = line
        evidence.push(line)
      } else if (sawReconnect && line.startsWith('slate.outcome: ') && !line.startsWith('slate.outcome: ignored')) {
        replayOutcome = line
        evidence.push(line)
      }
    }
    ctx.update({ evidence: [...evidence] })
    if (sawDisconnect && sawReconnect && replayReply && playedReceipt) break
    await sleep(150, ctx.signal)
  }

  const snap = await grabScreen(ctx, 'Replayed result', t.screenTimeoutMs)
  if (snap) snapshots.push(snap)

  const tasks = await fetchCloudTasks(ctx.cloud)
  if (tasks) evidence.push(`Cloud ledger snapshot fetched (${Object.keys(tasks).join(', ')})`)

  const ok = sawDisconnect && sawReconnect && Boolean(replayReply) && Boolean(playedReceipt)
  return {
    id: 'background-replay',
    status: ok ? 'pass' : 'fail',
    step: ok ? 'Passed' : 'Failed',
    summary: ok
      ? `Reconnected and replayed result with receipt (${playedReceipt.replace('slate.delivery: ', '')})${replayOutcome ? `, ${replayOutcome.replace('slate.outcome: ', '')}` : ''}.`
      : `Missing replay step (disconnect=${sawDisconnect}, reconnect=${sawReconnect}, replay=${Boolean(replayReply)}, played=${Boolean(playedReceipt)}).`,
    evidence,
    snapshots,
    startedAt,
    finishedAt: null,
  }
}
