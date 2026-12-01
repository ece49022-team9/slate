import assert from 'node:assert/strict'
import { test } from 'node:test'
import { applyScreenFrame, applySerialLine, initialBoardSnapshot } from '../src/bench/boardState.ts'
import { runCheck } from '../src/bench/checks.ts'
import { judgeAmp, judgeDisplay, judgeMcu, judgeMic } from '../src/bench/pcbChecks.ts'
import { encodeScreenFrame } from '../src/bench/screenFrame.ts'
import { SerialLink } from '../src/bench/serialLink.ts'
import { WebSerialTransport, classifySerialError } from '../src/bench/transport.ts'

const encoder = new TextEncoder()

function makeFrame(fill, frameNo) {
  const pixels = new Uint16Array(240 * 320)
  pixels.fill(fill)
  return encodeScreenFrame(pixels, 240, 320, { frame: frameNo })
}

function makeAudioChunk(samples) {
  const bytes = samples * 2
  const out = new Uint8Array(3 + bytes)
  out[0] = 0
  out[1] = bytes & 0xff
  out[2] = bytes >>> 8
  for (let i = 0; i < bytes; i++) out[3 + i] = (i * 17) & 0xff
  return out
}

function createHarness(responder) {
  let audioFrames = 0
  let audioBytes = 0
  const sent = []
  let link
  link = new SerialLink(
    async data => {
      sent.push(new TextDecoder().decode(data))
      await responder(data, link)
    },
    {
      onAudio(pcm) {
        audioFrames++
        audioBytes += pcm.length
      },
    },
  )
  const controller = new AbortController()
  const updates = []
  const ctx = {
    link,
    lines: () => link.lines,
    audioCount: () => ({ frames: audioFrames, bytes: audioBytes }),
    signal: controller.signal,
    update: patch => updates.push(patch),
    waitAction: async (_msg, actions, autoId) => autoId ?? actions[0].id,
    timing: {
      speakWindowMs: 20,
      muteDrainMs: 20,
      muteObserveMs: 120,
      turnTimeoutMs: 2000,
      reconnectTimeoutMs: 2000,
      approvalHoldMs: 40,
      screenTimeoutMs: 500,
      micProbeMs: 40,
      fpsWaitMs: 40,
    },
  }
  return { link, sent, updates, ctx }
}

function feedText(link, text) {
  link.feed(encoder.encode(text))
}

test('mute-mic check passes when audio streams while listening and stops when muted', async () => {
  let streaming = false
  let muted = false
  let frameSeq = 1
  const timers = []
  const { ctx } = createHarness((data, link) => {
    const cmd = new TextDecoder().decode(data)
    if (cmd === '1') {
      muted = false
      feedText(link, 'slate.state: 1\r\n')
    } else if (cmd === 'a') {
      streaming = true
      feedText(link, 'slate.audio: streaming\r\n')
      const timer = setInterval(() => {
        if (streaming && !muted) link.feed(makeAudioChunk(80))
      }, 10)
      timers.push(timer)
    } else if (cmd === '2') {
      muted = true
      feedText(link, 'slate.state: 2\r\n')
    } else if (cmd === 'v') {
      link.feed(makeFrame(0x2104, frameSeq++))
    } else if (cmd === 'x') {
      streaming = false
      feedText(link, 'slate.audio: off\r\n')
    } else if (cmd === '0') {
      muted = false
      feedText(link, 'slate.state: 0\r\n')
    }
  })
  try {
    const result = await runCheck('mute-mic', ctx)
    assert.equal(result.status, 'pass', result.summary)
    assert.equal(result.snapshots.length, 1)
  } finally {
    for (const timer of timers) clearInterval(timer)
  }
})

test('mute-mic check fails if audio leaks while muted', async () => {
  const timers = []
  const { ctx } = createHarness((data, link) => {
    const cmd = new TextDecoder().decode(data)
    if (cmd === '1') feedText(link, 'slate.state: 1\r\n')
    else if (cmd === 'a') {
      feedText(link, 'slate.audio: streaming\r\n')
      timers.push(setInterval(() => link.feed(makeAudioChunk(80)), 15))
    } else if (cmd === '2') feedText(link, 'slate.state: 2\r\n')
    else if (cmd === 'v') link.feed(makeFrame(0x2104, 1))
    else if (cmd === 'x') feedText(link, 'slate.audio: off\r\n')
    else if (cmd === '0') feedText(link, 'slate.state: 0\r\n')
  })
  try {
    const result = await runCheck('mute-mic', ctx)
    assert.equal(result.status, 'fail')
    assert.match(result.summary, /leaked/i)
  } finally {
    for (const timer of timers) clearInterval(timer)
  }
})

test('voice-weather check passes on completed turn with changed screen pixels', async () => {
  let screenColor = 0x0000
  let frameNo = 1
  const { ctx } = createHarness((data, link) => {
    const cmd = new TextDecoder().decode(data)
    if (cmd.startsWith('@')) {
      const reqId = cmd.slice(1).split(' ')[0]
      feedText(link, `slate.device:${reqId} {"ok":true,"state":0,"color":"#34d399","radius":24,"cloud":true}\r\n`)
    } else if (cmd === 'z') {
      screenColor = 0x0000
      feedText(link, 'slate.display: cleared\r\n')
    } else if (cmd === 'v') {
      link.feed(makeFrame(screenColor, frameNo++))
    } else if (cmd === '1') {
      feedText(link, 'slate.state: 1\r\n')
    } else if (cmd === '3') {
      screenColor = 0x07e0
      feedText(
        link,
        [
          'slate.state: 3',
          'slate.transcript: What is the weather in San Francisco?',
          'slate.display: card weather',
          'slate.reply: It is 64 degrees and sunny in San Francisco.',
          'slate.outcome: completed turn001',
          'slate.state: 0',
          '',
        ].join('\r\n'),
      )
    }
  })
  const result = await runCheck('voice-weather', ctx)
  assert.equal(result.status, 'pass', result.summary)
  assert.equal(result.snapshots.length, 2)
})

test('wifi-cut check passes when interrupted latches and never flips to completed', async () => {
  let frameNo = 1
  const { ctx } = createHarness((data, link) => {
    const cmd = new TextDecoder().decode(data)
    if (cmd === '1') feedText(link, 'slate.state: 1\r\n')
    else if (cmd === '3') feedText(link, 'slate.state: 3\r\nslate.transcript: Count slowly\r\n')
    else if (cmd === '!net scan\n') {
      feedText(
        link,
        [
          'slate.net: down reason=8',
          'slate.outcome: interrupted turn42 cloud link lost',
          'slate.cloud: disconnected',
          'slate.net: up 192.168.1.20 rssi=-52 dBm ssid=Home',
          'slate.cloud: connected',
          'slate.outcome: ignored completed for interrupted turn turn42',
          '',
        ].join('\r\n'),
      )
    } else if (cmd === 'v') {
      link.feed(makeFrame(0xf800, frameNo++))
    }
  })
  const result = await runCheck('wifi-cut', ctx)
  assert.equal(result.status, 'pass', result.summary)
  assert.ok(result.evidence.some(line => line.includes('interrupted turn42')))
})

test('wifi-cut check fails if a completed outcome leaks for the interrupted turn', async () => {
  const { ctx } = createHarness((data, link) => {
    const cmd = new TextDecoder().decode(data)
    if (cmd === '1') feedText(link, 'slate.state: 1\r\n')
    else if (cmd === '3') feedText(link, 'slate.state: 3\r\n')
    else if (cmd === '!net scan\n') {
      feedText(
        link,
        [
          'slate.cloud: disconnected',
          'slate.outcome: interrupted turn42 cloud link lost',
          'slate.cloud: connected',
          'slate.outcome: completed turn42',
          '',
        ].join('\r\n'),
      )
    } else if (cmd === 'v') link.feed(makeFrame(0xf800, 1))
  })
  const result = await runCheck('wifi-cut', ctx)
  assert.equal(result.status, 'fail')
  assert.match(result.summary, /flipped to completed/i)
})

test('approval check passes when held, approved via y, and completed', async () => {
  let frameNo = 1
  const { ctx } = createHarness((data, link) => {
    const cmd = new TextDecoder().decode(data)
    if (cmd === '1') feedText(link, 'slate.state: 1\r\n')
    else if (cmd === '3') {
      feedText(
        link,
        'slate.state: 3\r\nslate.approval: pending req_99 until answered or cleared: echo hello\r\n',
      )
    } else if (cmd === 'y') {
      feedText(link, 'slate.approval: approved req_99\r\nslate.outcome: completed turn99\r\n')
    } else if (cmd === 'v') {
      link.feed(makeFrame(0xffe0, frameNo++))
    }
  })
  const result = await runCheck('approval', ctx)
  assert.equal(result.status, 'pass', result.summary)
  assert.equal(result.snapshots.length, 2)
})

test('background-replay check passes when task replays after reconnect with played receipt', async () => {
  const { ctx } = createHarness((data, link) => {
    const cmd = new TextDecoder().decode(data)
    if (cmd === '1') feedText(link, 'slate.state: 1\r\n')
    else if (cmd === '3') {
      feedText(link, 'slate.state: 3\r\nslate.reply: Started checking Tokyo weather.\r\nslate.state: 0\r\n')
    } else if (cmd === '!net scan\n') {
      feedText(
        link,
        [
          'slate.cloud: disconnected',
          'slate.cloud: connected',
          'slate.reply: Tokyo is 18 degrees and clear.',
          'slate.outcome: completed replay-1',
          'slate.delivery: played dtask1-2',
          '',
        ].join('\r\n'),
      )
    } else if (cmd === 'v') link.feed(makeFrame(0x001f, 1))
  })
  const result = await runCheck('background-replay', ctx)
  assert.equal(result.status, 'pass', result.summary)
  assert.ok(result.evidence.some(line => line.includes('dtask1-2')))
})

test('pcb-bringup check validates status, 240x320 screen, mic, display and amp lines', async () => {
  const { link, ctx } = createHarness((data, linkRef) => {
    const cmd = new TextDecoder().decode(data)
    if (cmd.startsWith('@')) {
      const reqId = cmd.slice(1).split(' ')[0]
      feedText(linkRef, `slate.device:${reqId} {"ok":true,"state":0,"color":"#34d399","radius":24}\r\n`)
    } else if (cmd === 'v') {
      linkRef.feed(makeFrame(0x07e0, 1))
    } else if (cmd === '1') {
      feedText(linkRef, 'slate.state: 1\r\nslate.mic: 8000 samples, rms=145, peak=912\r\n')
    } else if (cmd === '0') {
      feedText(linkRef, 'slate.state: 0\r\n')
    }
  })
  feedText(
    link,
    [
      'slate.boot: PCB image, status LED on GPIO48 blinks while the main loop runs',
      'slate.boot: TFT on SCK=12 MOSI=11 CS=10 DC=14 RESET=21 BACKLIGHT=-1',
      'slate.display: ST7789 240x320 set up',
      'slate.pdm: I2S0 PDM capture on CLK=4 DATA=5 at 16000 Hz',
      'slate.mic.check: left min=-1200 max=1180 ac_rms=42.5 moving right min=0 max=0 ac_rms=0.0 flat',
      'slate.speaker: MAX98357A on BCLK=6 LRCLK=17 DIN=15 SD_MODE GPIO16 driven high, amp on',
      'slate.oled: 66 frames in 2000 ms (33.0 fps)',
      '',
    ].join('\r\n'),
  )
  const result = await runCheck('pcb-bringup', ctx)
  assert.equal(result.status, 'pass', result.summary)
  assert.ok(result.pcbItems.every(item => item.status === 'pass'))
})

test('pcb judges catch rail-to-rail noise, wrong mic slot, low fps, bad amp and bad MCU', () => {
  assert.equal(
    judgeMic(['slate.mic.check: left min=-32768 max=32767 ac_rms=15000.0 moving right min=0 max=0 ac_rms=0.0 flat']).status,
    'fail',
  )
  assert.equal(
    judgeMic(['slate.mic.check: left min=0 max=0 ac_rms=0.0 flat right min=-900 max=900 ac_rms=25.0 moving']).status,
    'fail',
  )
  assert.equal(judgeDisplay(['slate.oled: 20 frames in 2000 ms (10.0 fps)']).status, 'fail')
  assert.equal(
    judgeAmp(['slate.speaker: MAX98357A on BCLK=6 LRCLK=17 DIN=15 SD_MODE floating']).status,
    'fail',
  )
  assert.equal(
    judgeMcu(['slate.mcu: chip=ESP32-S3 rev=2 cores=2 flash=8388608 psram=8388608']).status,
    'fail',
  )
  assert.equal(
    judgeMcu(['slate.mcu: chip=ESP32-S3 rev=2 cores=2 flash=16777216 psram=8388608 free_psram=8000000']).status,
    'pass',
  )
})

test('boardState tracks serial lines, receipts and screen frames accurately', () => {
  let state = initialBoardSnapshot()
  state = applySerialLine(state, 'slate.net: up 10.0.0.5 rssi=-55 dBm ssid=Purdue')
  state = applySerialLine(state, 'slate.cloud: connected')
  state = applySerialLine(state, 'slate.state: 1')
  state = applySerialLine(state, 'slate.mic: 8000 samples, rms=321, peak=1400')
  state = applySerialLine(state, 'slate.approval: pending req7 until answered or cleared: rm -rf /tmp/x')
  state = applySerialLine(state, 'slate.outcome: interrupted t99 cloud link lost')
  state = applyScreenFrame(
    state,
    {
      width: 240,
      height: 320,
      frame: 11,
      flags: 0,
      format: 2,
      formatName: 'runs',
      pattern: false,
      copyUs: 510,
      wireBytes: 2400,
      pixels: new Uint16Array(0),
    },
    44,
  )
  assert.equal(state.net.ip, '10.0.0.5')
  assert.equal(state.net.ssid, 'Purdue')
  assert.equal(state.cloud, 'connected')
  assert.equal(state.state, 'listening')
  assert.equal(state.mic.rms, 321)
  assert.equal(state.approval.state, 'pending')
  assert.equal(state.approval.requestId, 'req7')
  assert.equal(state.outcome.kind, 'interrupted')
  assert.equal(state.screen.frame, 11)
  assert.equal(state.screen.roundTripMs, 44)
})

test('WebSerialTransport classifies busy port errors and survives unplug + replug', async () => {
  const busy = new Error('Failed to open serial port.')
  busy.name = 'NetworkError'
  assert.match(classifySerialError(busy), /Port is busy/i)

  const serialEvents = new EventTarget()
  let currentController
  const makeFakePort = () => {
    let opened = false
    const readable = new ReadableStream({
      start(controller) {
        currentController = controller
      },
    })
    const writable = new WritableStream({ write() {} })
    return {
      getInfo: () => ({ usbVendorId: 0x303a, usbProductId: 0x1001 }),
      open: async () => {
        opened = true
      },
      setSignals: async () => {},
      close: async () => {
        opened = false
      },
      get readable() {
        return opened ? readable : null
      },
      get writable() {
        return opened ? writable : null
      },
    }
  }

  let activePort = makeFakePort()
  const fakeSerial = Object.assign(serialEvents, {
    getPorts: async () => [activePort],
  })

  const statuses = []
  const chunks = []
  const transport = new WebSerialTransport(
    activePort,
    {
      onData: chunk => chunks.push(new TextDecoder().decode(chunk)),
      onStatus: (status, detail) => statuses.push({ status, detail }),
    },
    fakeSerial,
  )

  await transport.open()
  currentController.enqueue(encoder.encode('slate.state: 0\r\n'))
  await new Promise(resolve => setTimeout(resolve, 20))
  assert.equal(chunks[0], 'slate.state: 0\r\n')

  const disconnectEvent = new Event('disconnect')
  Object.defineProperty(disconnectEvent, 'target', { value: activePort })
  serialEvents.dispatchEvent(disconnectEvent)
  await new Promise(resolve => setTimeout(resolve, 30))
  assert.ok(statuses.some(s => s.status === 'reconnecting'))

  activePort = makeFakePort()
  const connectEvent = new Event('connect')
  Object.defineProperty(connectEvent, 'target', { value: activePort })
  serialEvents.dispatchEvent(connectEvent)
  await new Promise(resolve => setTimeout(resolve, 30))
  assert.equal(statuses[statuses.length - 1].status, 'connected')

  currentController.enqueue(encoder.encode('slate.state: 1\r\n'))
  await new Promise(resolve => setTimeout(resolve, 20))
  assert.ok(chunks.includes('slate.state: 1\r\n'))

  await transport.close()
  assert.equal(statuses[statuses.length - 1].status, 'closed')
})
