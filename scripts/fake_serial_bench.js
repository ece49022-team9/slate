(() => {
  const FRAMES_B64 = window.__BENCH_FAKE_FRAMES__ || {};
  const encoder = new TextEncoder();
  const decoder = new TextDecoder();
  const decodeB64 = b64 => Uint8Array.from(atob(b64), c => c.charCodeAt(0));
  const audioPacket = samples => {
    const bytes = samples * 2;
    const out = new Uint8Array(3 + bytes);
    out[0] = 0;
    out[1] = bytes & 0xff;
    out[2] = bytes >>> 8;
    for (let i = 0; i < bytes; i++) out[3 + i] = (i * 29 + 7) & 0xff;
    return out;
  };

  const serialEvents = new EventTarget();
  let busyOnce = true;
  let activePort = null;
  let activeController = null;
  let streaming = false;
  let muted = false;
  let currentScene = 'idle';
  let frameCounter = 1;
  let streamTimer = null;
  let pendingScenario = 'weather';
  let cmdBuf = '';

  const emitText = text => {
    if (!activeController) return;
    try {
      activeController.enqueue(encoder.encode(text));
    } catch {
      return;
    }
  };

  const emitFrame = () => {
    const raw = decodeB64(FRAMES_B64[currentScene] || FRAMES_B64.idle);
    if (!activeController) return;
    for (let i = 0; i < raw.length; i += 257) {
      try {
        activeController.enqueue(raw.subarray(i, i + 257));
      } catch {
        return;
      }
    }
    emitText(
      `slate.screen: frame ${frameCounter++} sent ${raw.length} bytes (runs) in 18200 us; copy 420 us, encode 910 us\r\n`,
    );
  };

  const handleCommand = line => {
    if (line.startsWith('@')) {
      const reqId = line.slice(1).split(' ')[0];
      const payload = JSON.stringify({
        ok: true,
        state: 0,
        color: '#34d399',
        radius: 24,
        network: true,
        rssi: -54,
        cloud: true,
        text: '',
      });
      emitText(`slate.device:${reqId} ${payload}\r\n`);
    } else if (line === '!net scan') {
      if (pendingScenario === 'wifi-cut') {
        currentScene = 'interrupted';
        emitText('slate.net: down reason=8\r\n');
        emitText('slate.outcome: interrupted turn-cut-1 cloud link lost\r\n');
        emitText('slate.cloud: disconnected\r\n');
        setTimeout(() => {
          emitText('slate.net: up 192.168.1.42 rssi=-54 dBm ssid=DemoWiFi\r\n');
          emitText('slate.cloud: connected\r\n');
          emitText('slate.outcome: ignored completed for interrupted turn turn-cut-1\r\n');
        }, 180);
      } else if (pendingScenario === 'replay') {
        emitText('slate.net: down reason=8\r\n');
        emitText('slate.cloud: disconnected\r\n');
        setTimeout(() => {
          currentScene = 'replay';
          emitText('slate.net: up 192.168.1.42 rssi=-54 dBm ssid=DemoWiFi\r\n');
          emitText('slate.cloud: connected\r\n');
          emitText('slate.reply: Tokyo is 18 degrees and clear right now.\r\n');
          emitText('slate.outcome: completed replay-turn-9\r\n');
          emitText('slate.delivery: played dtask42-2\r\n');
        }, 180);
      }
    }
  };

  const handleKey = ch => {
    if (cmdBuf) {
      if (ch === '\n') {
        const line = cmdBuf;
        cmdBuf = '';
        handleCommand(line);
      } else if (ch !== '\r') {
        cmdBuf += ch;
      }
      return;
    }
    if (ch === '@' || ch === '!') {
      cmdBuf = ch;
      return;
    }
    if (ch === 'v') {
      emitFrame();
    } else if (ch === 'z') {
      currentScene = 'idle';
      emitText('slate.display: cleared\r\n');
    } else if (ch === '1') {
      muted = false;
      emitText('slate.state: 1\r\n');
      emitText('slate.mic: 8000 samples, rms=284, peak=1420\r\n');
    } else if (ch === '2') {
      muted = true;
      currentScene = 'muted';
      emitText('slate.state: 2\r\n');
    } else if (ch === '0') {
      muted = false;
      currentScene = 'idle';
      emitText('slate.state: 0\r\n');
    } else if (ch === 'a') {
      streaming = true;
      emitText('slate.audio: streaming\r\n');
      if (streamTimer) clearInterval(streamTimer);
      streamTimer = setInterval(() => {
        if (streaming && !muted && activeController) {
          try {
            activeController.enqueue(audioPacket(80));
          } catch {
            return;
          }
        }
      }, 30);
    } else if (ch === 'x') {
      streaming = false;
      if (streamTimer) {
        clearInterval(streamTimer);
        streamTimer = null;
      }
      emitText('slate.audio: off\r\n');
    } else if (ch === '3') {
      emitText('slate.state: 3\r\n');
      if (pendingScenario === 'weather') {
        setTimeout(() => {
          currentScene = 'weather';
          emitText('slate.transcript: What is the weather in San Francisco?\r\n');
          emitText('slate.display: card weather\r\n');
          emitText('slate.reply: It is 64 degrees and sunny in San Francisco.\r\n');
          emitText('slate.outcome: completed turn-weather-1\r\n');
          emitText('slate.state: 0\r\n');
        }, 100);
      } else if (pendingScenario === 'wifi-cut') {
        emitText('slate.transcript: Count slowly to ten\r\n');
      } else if (pendingScenario === 'approval') {
        setTimeout(() => {
          currentScene = 'approval';
          emitText('slate.cloud.approval: requested\r\n');
          emitText('slate.approval: pending req-demo-7 until answered or cleared: echo hello\r\n');
        }, 90);
      } else if (pendingScenario === 'replay') {
        setTimeout(() => {
          emitText('slate.transcript: Check Tokyo weather in the background\r\n');
          emitText('slate.reply: Accepted. I will check Tokyo weather in the background.\r\n');
          emitText('slate.state: 0\r\n');
        }, 90);
      }
    } else if (ch === 'y') {
      currentScene = 'weather';
      emitText('slate.approval: approved req-demo-7\r\n');
      emitText('slate.outcome: completed turn-approval-7\r\n');
      emitText('slate.state: 0\r\n');
    } else if (ch === 'n') {
      emitText('slate.approval: declined req-demo-7\r\n');
      emitText('slate.outcome: unable_to_continue turn-approval-7\r\n');
      emitText('slate.state: 0\r\n');
    } else if (ch === 't') {
      emitText('slate.speaker: test tone done\r\n');
    }
  };

  const createPort = () => {
    let opened = false;
    let readable = null;
    let writable = null;
    return {
      getInfo: () => ({ usbVendorId: 0x303a, usbProductId: 0x1001 }),
      open: async () => {
        if (busyOnce) {
          busyOnce = false;
          throw new DOMException('Failed to open serial port.', 'NetworkError');
        }
        opened = true;
        readable = new ReadableStream({
          start(controller) {
            activeController = controller;
            setTimeout(() => {
              emitText(
                [
                  'slate.boot: PCB image, status LED on GPIO48 blinks while the main loop runs',
                  'slate.boot: TFT on SCK=12 MOSI=11 CS=10 DC=14 RESET=21 BACKLIGHT=-1',
                  'slate.display: ST7789 240x320 set up',
                  'slate.pdm: I2S0 PDM capture on CLK=4 DATA=5 at 16000 Hz',
                  'slate.mic.check: left min=-1120 max=1140 ac_rms=46.2 moving right min=0 max=0 ac_rms=0.0 flat',
                  'slate.speaker: MAX98357A on BCLK=6 LRCLK=17 DIN=15 SD_MODE GPIO16 driven high, amp on',
                  'slate.oled: 66 frames in 2000 ms (33.0 fps)',
                  'slate.net: up 192.168.1.42 rssi=-54 dBm ssid=DemoWiFi',
                  'slate.cloud: connected',
                  'slate.state: 0',
                  '',
                ].join('\r\n'),
              );
            }, 40);
          },
        });
        writable = new WritableStream({
          write(chunk) {
            const text = decoder.decode(chunk);
            for (const ch of text) handleKey(ch);
          },
        });
      },
      setSignals: async () => {},
      close: async () => {
        opened = false;
        readable = null;
        writable = null;
        if (streamTimer) {
          clearInterval(streamTimer);
          streamTimer = null;
        }
      },
      get readable() {
        return opened ? readable : null;
      },
      get writable() {
        return opened ? writable : null;
      },
    };
  };

  window.__benchFake = {
    setScenario: name => {
      pendingScenario = name;
    },
    unplug: () => {
      const prev = activePort;
      if (activeController) {
        try {
          activeController.error(new DOMException('The device has been lost.', 'NetworkError'));
        } catch {
          activeController = null;
        }
        activeController = null;
      }
      activePort = null;
      const evt = new Event('disconnect');
      Object.defineProperty(evt, 'target', { value: prev });
      serialEvents.dispatchEvent(evt);
    },
    replug: () => {
      activePort = createPort();
      const evt = new Event('connect');
      Object.defineProperty(evt, 'target', { value: activePort });
      serialEvents.dispatchEvent(evt);
    },
  };

  Object.defineProperty(navigator, 'serial', {
    configurable: true,
    value: Object.assign(serialEvents, {
      requestPort: async () => {
        activePort = createPort();
        return activePort;
      },
      getPorts: async () => (activePort ? [activePort] : []),
    }),
  });
})();
