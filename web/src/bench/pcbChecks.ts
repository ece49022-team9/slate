export const PCB_FLASH_BYTES = 16 * 1024 * 1024
export const PCB_PSRAM_BYTES = 8 * 1024 * 1024
export const PCB_TARGET_FPS = 33
export const PCB_MIC_SLOT: 'left' | 'right' = 'left'

export const PCB_EXPECTED = {
  image: 'slate.boot: PCB image',
  tft: 'slate.boot: TFT on SCK=12 MOSI=11 CS=10 DC=14 RESET=21 BACKLIGHT=-1',
  panel: 'slate.display: ST7789',
  pdm: 'slate.pdm: I2S0 PDM capture on CLK=4 DATA=5 at 16000 Hz',
  levels: 'slate.mic.check: ',
  amp: 'slate.speaker: MAX98357A on BCLK=6 LRCLK=17 DIN=15',
  ampOn: 'SD_MODE GPIO16 driven high, amp on',
}

const FPS_RE = /slate\.oled: \d+ frames in \d+ ms \(([\d.]+) fps\)/
const LEVEL_RE = /(left|right) min=(-?\d+) max=(-?\d+) ac_rms=([\d.]+) (flat|moving)/g

export type PcbItemResult = {
  name: string
  status: 'pass' | 'fail' | 'skip'
  detail: string
  confirm?: string
}

function findLine(lines: string[], needle: string): string | undefined {
  return lines.find(line => line.includes(needle))
}

export function judgeMcu(lines: string[]): PcbItemResult {
  const reports = lines.filter(line => line.startsWith('slate.mcu: chip='))
  if (!reports.length) {
    return {
      name: 'MCU & memory',
      status: 'skip',
      detail: 'No slate.mcu line (only printed by the bring-up image).',
    }
  }
  const fields: Record<string, string> = {}
  for (const match of reports[reports.length - 1].matchAll(/(\w+)=(\S+)/g)) {
    fields[match[1]] = match[2]
  }
  const problems: string[] = []
  if (!(fields.chip ?? '').startsWith('ESP32-S3')) {
    problems.push(`chip=${fields.chip ?? 'unknown'}`)
  }
  if (fields.flash !== String(PCB_FLASH_BYTES)) {
    problems.push(`flash=${fields.flash ?? 'unknown'} bytes, expected ${PCB_FLASH_BYTES}`)
  }
  if (fields.psram !== String(PCB_PSRAM_BYTES)) {
    problems.push(`psram=${fields.psram ?? 'unknown'} bytes, expected ${PCB_PSRAM_BYTES}`)
  }
  if (problems.length) {
    return { name: 'MCU & memory', status: 'fail', detail: problems.join('; ') }
  }
  return {
    name: 'MCU & memory',
    status: 'pass',
    detail: `${fields.chip} rev ${fields.rev ?? '?'}, ${fields.cores ?? '?'} cores, 16 MB flash and 8 MB PSRAM (${fields.free_psram ?? '?'} B free)`,
  }
}

export function judgeDisplay(lines: string[], targetFps = PCB_TARGET_FPS): PcbItemResult {
  const errors = lines.filter(line => line.startsWith('slate.display: ERROR'))
  if (errors.length) {
    return { name: 'Display (ST7789)', status: 'fail', detail: errors[0] }
  }
  const rates: number[] = []
  for (const line of lines) {
    const match = FPS_RE.exec(line)
    if (match) rates.push(Number(match[1]))
  }
  const hasTftPins = Boolean(findLine(lines, PCB_EXPECTED.tft))
  const hasPanel = Boolean(findLine(lines, PCB_EXPECTED.panel))
  const hasBootLog = Boolean(findLine(lines, 'slate.boot:'))
  if (hasBootLog && !hasPanel && findLine(lines, PCB_EXPECTED.image)) {
    return {
      name: 'Display (ST7789)',
      status: 'fail',
      detail: 'Boot log seen, but ST7789 never reported set up.',
    }
  }
  if (!rates.length) {
    return {
      name: 'Display (ST7789)',
      status: 'skip',
      detail: 'Waiting for a slate.oled frame rate line (printed every 2 s).',
    }
  }
  const latest = rates[rates.length - 1]
  if (latest < 0.9 * targetFps) {
    return {
      name: 'Display (ST7789)',
      status: 'fail',
      detail: `Drawing at ${latest.toFixed(1)} fps, below 90% of ${targetFps} fps.`,
    }
  }
  const prefix = hasTftPins || hasPanel ? 'ST7789 set up, ' : ''
  return {
    name: 'Display (ST7789)',
    status: 'pass',
    detail: `${prefix}drawing at ${latest.toFixed(1)} fps.`,
    confirm: 'Confirm the breathing orb is visible on the physical panel.',
  }
}

export function judgeMic(lines: string[], slot: 'left' | 'right' = PCB_MIC_SLOT): PcbItemResult {
  const report = findLine(lines, PCB_EXPECTED.levels)
  if (!report) {
    const hasPdm = Boolean(findLine(lines, PCB_EXPECTED.pdm))
    const hasBoot = Boolean(findLine(lines, PCB_EXPECTED.image))
    if (hasBoot && !hasPdm) {
      return {
        name: 'PDM microphone',
        status: 'fail',
        detail: 'I2S0 PDM capture did not start; inspect slate.pdm lines.',
      }
    }
    return {
      name: 'PDM microphone',
      status: 'skip',
      detail: 'No slate.mic.check boot line seen yet (press RST to capture boot check).',
    }
  }
  const found: Record<string, { low: number; high: number; state: string }> = {}
  for (const match of report.matchAll(LEVEL_RE)) {
    found[match[1]] = { low: Number(match[2]), high: Number(match[3]), state: match[5] }
  }
  const other = slot === 'left' ? 'right' : 'left'
  const connector = { left: 'J4', right: 'J3' }
  const target = found[slot] ?? { low: 0, high: 0, state: 'flat' }
  const alternate = found[other] ?? { low: 0, high: 0, state: 'flat' }
  if (target.state === 'moving' && target.low <= -32000 && target.high >= 32000) {
    return {
      name: 'PDM microphone',
      status: 'fail',
      detail: `The ${slot} slot swings rail to rail (undriven data line noise): ${report}`,
    }
  }
  if (target.state === 'moving' && alternate.state === 'flat') {
    return {
      name: 'PDM microphone',
      status: 'pass',
      detail: `Mic answers cleanly on ${slot} slot (${connector[slot]}): ${report}`,
    }
  }
  if (target.state === 'moving') {
    return {
      name: 'PDM microphone',
      status: 'pass',
      detail: `Both slots move on shared PDM data line (cannot distinguish J3 from J4): ${report}`,
      confirm: `Confirm the mic is seated in ${connector[slot]}.`,
    }
  }
  if (alternate.state === 'moving') {
    return {
      name: 'PDM microphone',
      status: 'fail',
      detail: `Mic answers on ${other} slot (${connector[other]}) instead of ${slot} (${connector[slot]}): ${report}`,
    }
  }
  return {
    name: 'PDM microphone',
    status: 'fail',
    detail: `No mic answered on either slot. Check ${connector[slot]}, 3.3 V on pin 1, clock on pin 4: ${report}`,
  }
}

export function judgeAmp(lines: string[]): PcbItemResult {
  const failures = lines.filter(
    line => line.startsWith('slate.speaker:') && (line.includes('failed') || line.includes('ERROR')),
  )
  if (failures.length) {
    return { name: 'MAX98357A speaker amp', status: 'fail', detail: failures[0] }
  }
  const line = findLine(lines, PCB_EXPECTED.amp)
  if (!line) {
    if (findLine(lines, PCB_EXPECTED.image)) {
      return {
        name: 'MAX98357A speaker amp',
        status: 'fail',
        detail: 'MAX98357A I2S output never started in the PCB boot log.',
      }
    }
    return {
      name: 'MAX98357A speaker amp',
      status: 'skip',
      detail: 'No MAX98357A boot line captured yet (press RST or run speaker tone t).',
    }
  }
  if (!line.includes(PCB_EXPECTED.ampOn)) {
    return {
      name: 'MAX98357A speaker amp',
      status: 'fail',
      detail: `SD_MODE GPIO16 is not driven high, so the amp stays shut down: ${line}`,
    }
  }
  return {
    name: 'MAX98357A speaker amp',
    status: 'pass',
    detail: 'I2S running and SD_MODE GPIO16 driven high.',
    confirm: 'Press Speaker tone (t) to hear the 440 Hz half-second tone.',
  }
}
