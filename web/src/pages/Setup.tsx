import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, NetworkError, type Claim, type Device } from '../api.ts'
import { rememberDevice } from '../cachedDevices.ts'
import { api } from '../deviceApi.ts'
import { events } from '../events.ts'
import { readCachedDevices, readCachedOrigin, writeCachedOrigin } from '../pwa.ts'
import { SlateLink, SetupError, type JoinStep } from '../setup/link.ts'
import type { Hello, Network } from '../setup/protocol.ts'
import { openBluetooth, openBridge, openSerial, support, type Support, type Transport } from '../setup/transports.ts'
import type { Choice, Failure } from '../setup/WifiStep.tsx'
import { offlineHintFor, primaryWay, scanIntro, type Way } from '../setup/hints.ts'
import { homeApi } from '../setup/homeApi.ts'
import { useOfflineHint } from '../ui/hint.ts'
import { Label, type Tone } from '../ui/Label.tsx'

const loadDemo = () => import('../setup/demo.ts')
const loadWifiStep = () => import('../setup/WifiStep.tsx')
const loadFirstTurn = () => import('./FirstTurn.tsx')
const loadHomeStep = () => import('../setup/HomeStep.tsx')
const HomeStep = lazy(() => loadHomeStep().then(m => ({ default: m.HomeStep })))
const WifiStep = lazy(() => loadWifiStep().then(m => ({ default: m.WifiStep })))
const FirstTurn = lazy(() => loadFirstTurn().then(m => ({ default: m.FirstTurn })))

function isDemoHardware(hardwareId?: string): boolean {
  if (!hardwareId) return false
  try {
    return sessionStorage.getItem('slate.demo.hardware') === hardwareId
  } catch {
    return false
  }
}

type Phase =
  | { name: 'connect' }
  | { name: 'reopening' }
  | { name: 'hotspot'; claim?: Claim; expired?: boolean; waitingSince: number }
  | { name: 'pairing'; slate: string; code?: string; how: Transport['kind'] }
  | { name: 'linking' }
  | { name: 'relink'; verifier?: string; hardwareId: string; slateName?: string; claimId?: string }
  | { name: 'wifi'; failed?: Failure }
  | { name: 'joining'; network: string; step: JoinStep }
  | { name: 'reaching'; network: string; since: number }
  | { name: 'unreached'; network: string; internet: boolean }
  | { name: 'portal'; network: string }
  | { name: 'home' }
  | { name: 'hello' }
  | { name: 'finished' }

const ONLINE_WAIT_MS = 90_000
const stages: Record<Phase['name'], [Tone, string]> = {
  connect: ['idle', 'Connect'],
  reopening: ['working', 'Opening setup'],
  hotspot: ['working', 'Slate Wi-Fi'],
  pairing: ['working', 'Pairing'],
  linking: ['working', 'Linking'],
  relink: ['bad', 'Already linked'],
  wifi: ['idle', 'Wi-Fi'],
  joining: ['working', 'Joining'],
  reaching: ['working', 'Connecting'],
  unreached: ['bad', 'No connection'],
  portal: ['bad', 'Sign-in page'],
  home: ['good', 'Home'],
  hello: ['good', 'Online'],
  finished: ['good', 'Done'],
}
const progress: Record<Phase['name'], number> = {
  connect: 1, reopening: 1, hotspot: 2, pairing: 1, linking: 1, relink: 1, wifi: 2, joining: 3, reaching: 3, unreached: 3, portal: 3, home: 4, hello: 5, finished: 5,
}

const LOCAL = ['127.0.0.1', 'localhost']
const DROPPED = 'Linking stopped because the connection dropped.'

function bridgeUrl(): string | null {
  const value = new URLSearchParams(location.search).get('bridge')
  if (!value || !LOCAL.includes(location.hostname)) return null
  try {
    const url = new URL(value)
    return url.protocol === 'ws:' && LOCAL.includes(url.hostname) ? url.toString() : null
  } catch {
    return null
  }
}

export function Setup({ deviceId, offline = false }: { deviceId?: string; offline?: boolean }) {
  const wifiOnly = Boolean(deviceId)
  const [phase, setPhase] = useState<Phase>({ name: 'connect' })
  const [abilities, setAbilities] = useState<Support>()
  const [error, setError] = useState('')
  const [device, setDevice] = useState<Device | undefined>(() => deviceId ? readCachedDevices()?.devices.find(item => item.id === deviceId) : undefined)
  const [hello, setHello] = useState<Hello>()
  const [copied, setCopied] = useState(false)
  const [simulating, setSimulating] = useState(false)
  const link = useRef<SlateLink | null>(null)
  const [active, setActive] = useState<SlateLink>()
  const [initialScan, setInitialScan] = useState<Promise<Network[]> | undefined>(undefined)
  const phaseRef = useRef(phase)
  const sawOffline = useRef(false)
  const reachPause = useRef({ since: 0, at: 0, total: 0 })
  useEffect(() => { phaseRef.current = phase }, [phase])
  useEffect(() => { if (device && !deviceId) rememberDevice(device) }, [device, deviceId])
  useOfflineHint(offline ? offlineHintFor(phase, wifiOnly) : '')

  useEffect(() => { void support().then(setAbilities) }, [])
  useEffect(() => {
    if (!deviceId || phase.name !== 'connect') return
    let live = true
    const load = () => api.device(deviceId)
      .then(found => {
        if (!live) return
        setDevice(found)
        setError('')
      })
      .catch(failure => {
        if (!live || failure instanceof NetworkError) return
        setError(String(failure.message))
      })
    void load()
    const unsubscribe = events.subscribe(event => {
      if (event.type === 'device' && event.device_id === deviceId) {
        setDevice(current => current ? { ...current, online: event.online } : current)
      } else if (event.type === 'devices' || event.type === 'reconnect') {
        void load()
      }
    })
    const timer = setInterval(() => {
      if (!events.connected && document.visibilityState === 'visible') void load()
    }, 15_000)
    return () => { live = false; unsubscribe(); clearInterval(timer) }
  }, [deviceId, phase.name])
  useEffect(() => () => { void link.current?.close() }, [])

  useEffect(() => {
    if (phase.name !== 'reaching' || !device) return
    if (reachPause.current.since !== phase.since) reachPause.current = { since: phase.since, at: 0, total: 0 }
    if (offline) {
      if (!reachPause.current.at) reachPause.current.at = Date.now()
      return
    }
    if (reachPause.current.at) {
      reachPause.current.total += Date.now() - reachPause.current.at
      reachPause.current.at = 0
    }
    const startedAt = phase.since + reachPause.current.total
    let live = true
    let timer: ReturnType<typeof setTimeout>
    const advance = (found: Device) => {
      if (!live) return
      live = false
      clearTimeout(timer)
      setDevice(found)
      setPhase(wifiOnly ? { name: 'finished' } : { name: 'home' })
    }
    const check = async () => {
      if (!live) return
      try {
        const found = await api.device(device.id)
        if (!live) return
        if (found.online) {
          advance(found)
          return
        }
      } catch (failure) {
        console.warn('slate.setup: device check failed', failure)
      }
      if (!live) return
      if (Date.now() - startedAt > ONLINE_WAIT_MS) setPhase({ name: 'unreached', network: phase.network, internet: true })
      else timer = setTimeout(check, events.connected ? 3000 : 800)
    }
    const unsubscribe = events.subscribe(event => {
      if (event.type === 'device' && event.device_id === device.id && event.online) {
        advance({ ...device, online: true, last_seen_at: Date.now() / 1000 })
      } else if (event.type === 'reconnect') {
        clearTimeout(timer)
        void check()
      }
    })
    const deadline = setTimeout(() => {
      if (live) setPhase({ name: 'unreached', network: phase.network, internet: true })
    }, Math.max(0, ONLINE_WAIT_MS - (Date.now() - startedAt)))
    void check()
    return () => { live = false; unsubscribe(); clearTimeout(timer); clearTimeout(deadline) }
  }, [phase, device, wifiOnly, offline])

  const startHotspot = useCallback(async (alreadyReopened = false) => {
    void loadHomeStep()
    void loadFirstTurn()
    setError('')
    setCopied(false)
    if (wifiOnly) {
      sawOffline.current = alreadyReopened || !device?.online
      setPhase({ name: 'hotspot', waitingSince: Date.now() })
      return
    }
    setPhase({ name: 'hotspot', waitingSince: Date.now() })
    try {
      const claim = await api.createClaim()
      setPhase(now => now.name === 'hotspot' ? { ...now, claim, expired: false } : now)
    } catch (failure) {
      setError(failure instanceof NetworkError ? 'The setup code wasn’t made because the connection dropped.' : `Could not make a setup code: ${(failure as Error).message}`)
      setPhase({ name: 'connect' })
    }
  }, [wifiOnly, device?.online])

  useEffect(() => {
    if (phase.name !== 'hotspot') return
    let live = true
    let timer: ReturnType<typeof setTimeout>
    const poll = async () => {
      if (!live) return
      if (navigator.onLine === false) return
      try {
        if (wifiOnly && deviceId) {
          const found = await api.device(deviceId)
          if (!live) return
          setDevice(found)
          if (!found.online) sawOffline.current = true
          else if (sawOffline.current) {
            setPhase({ name: 'finished' })
            return
          }
        } else if (phase.claim && !phase.expired) {
          const status = await api.claim(phase.claim.id)
          if (!live) return
          if (status.status === 'needs_replace' && status.hardware_id) {
            setPhase({ name: 'relink', hardwareId: status.hardware_id, slateName: status.name, claimId: phase.claim.id })
            return
          }
          if (status.status === 'claimed' && status.device) {
            setDevice(status.device)
            if (status.device.online) setPhase({ name: 'home' })
            else setPhase({ name: 'reaching', network: 'your Wi-Fi', since: Date.now() })
            return
          }
          if (status.status === 'expired') {
            setPhase(now => now.name === 'hotspot' ? { ...now, expired: true } : now)
            return
          }
        }
      } catch (failure) {
        if (!(failure instanceof NetworkError)) console.warn('slate.setup: hotspot poll failed', failure)
      }
      if (live) timer = setTimeout(poll, events.connected ? 5000 : 1500)
    }
    const wake = () => {
      if (!live || document.visibilityState === 'hidden') return
      clearTimeout(timer)
      void poll()
    }
    const unsubscribe = events.subscribe(event => {
      if (event.type === 'claim' || event.type === 'device' || event.type === 'devices' || event.type === 'reconnect') {
        clearTimeout(timer)
        void poll()
      }
    })
    timer = setTimeout(poll, events.connected ? 3000 : 1000)
    document.addEventListener('visibilitychange', wake)
    window.addEventListener('online', wake)
    return () => {
      live = false
      unsubscribe()
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', wake)
      window.removeEventListener('online', wake)
    }
  }, [phase, wifiOnly, deviceId])

  const copyBundle = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      setTimeout(() => setCopied(false), 3000)
      return
    } catch {
      const box = document.createElement('textarea')
      box.value = text
      box.setAttribute('readonly', '')
      box.style.position = 'fixed'
      box.style.opacity = '0'
      document.body.appendChild(box)
      box.select()
      const ok = document.execCommand('copy')
      document.body.removeChild(box)
      if (ok) {
        setCopied(true)
        setTimeout(() => setCopied(false), 3000)
        return
      }
      setError('Could not copy automatically. Select the code below and copy it.')
    }
  }

  const simulateHotspot = async (claim?: Claim) => {
    setError('')
    setSimulating(true)
    try {
      const { demoSlate } = await loadDemo()
      if (wifiOnly && device) {
        demoSlate.goOffline()
        sawOffline.current = true
        await new Promise(resolve => setTimeout(resolve, 900))
        demoSlate.goOnline()
        return
      }
      if (!claim) return
      demoSlate.goOffline()
      const minted = await demoSlate.mintForClaim(claim.origin)
      const redeemed = await api.redeemClaim(claim.code, minted.verifier, minted.hardwareId, minted.name)
      if (redeemed.status === 'claimed') demoSlate.goOnline()
    } catch (failure) {
      setError(`Could not run demo handoff: ${(failure as Error).message}`)
    } finally {
      setSimulating(false)
    }
  }

  const attach = async (transport: Transport) => {
    void loadWifiStep()
    void loadFirstTurn()
    void loadHomeStep()
    const current = new SlateLink(transport)
    link.current = current
    setActive(current)
    setInitialScan(undefined)
    current.onClose(reason => {
      const now = phaseRef.current.name
      if (reason !== 'closed' && (now === 'wifi' || now === 'linking' || now === 'pairing')) {
        setError(`${transport.name} disconnected: ${reason}. Connect again to continue.`)
        setPhase({ name: 'connect' })
      }
    })
    const info = await current.hello()
    setHello(info)
    if (!wifiOnly) {
      setPhase({ name: 'linking' })
      let origin = readCachedOrigin()
      if (!origin) {
        origin = (await api.service()).origin
        writeCachedOrigin(origin)
      }
      const linked = await current.link(origin)
      const prefetchedScan = current.scan()
      prefetchedScan.catch(() => {})
      setInitialScan(prefetchedScan)
      try {
        setDevice(await api.register(linked.verifier, linked.hardwareId, info.name))
      } catch (failure) {
        if (failure instanceof ApiError && failure.status === 409 && failure.message === 'already_linked') {
          setPhase({ name: 'relink', ...linked, slateName: info.name })
          return
        }
        throw failure
      }
    } else {
      const prefetchedScan = current.scan()
      prefetchedScan.catch(() => {})
      setInitialScan(prefetchedScan)
    }
    setPhase({ name: 'wifi' })
  }

  const relink = async (target: Extract<Phase, { name: 'relink' }>) => {
    setError('')
    try {
      if (target.claimId) {
        const linked = await api.confirmClaim(target.claimId)
        setDevice(linked)
        if (isDemoHardware(target.hardwareId)) void loadDemo().then(({ demoSlate }) => { if (demoSlate.token) demoSlate.goOnline() })
        if (linked.online) setPhase({ name: 'home' })
        else setPhase({ name: 'reaching', network: 'your Wi-Fi', since: Date.now() })
        return
      }
      if (!target.verifier) return
      setDevice(await api.register(target.verifier, target.hardwareId, target.slateName ?? hello?.name ?? 'Slate', true))
      setPhase({ name: 'wifi' })
    } catch (failure) {
      setError(failure instanceof NetworkError ? DROPPED : (failure as Error).message)
    }
  }

  const cancelRelink = async (target: Extract<Phase, { name: 'relink' }>) => {
    if (target.claimId) {
      try {
        await api.cancelClaim(target.claimId)
      } catch {
        console.warn('slate.setup: claim cancel ignored')
      }
    }
    await link.current?.close()
    location.hash = '#/'
  }

  const connect = async (how: Transport['kind']) => {
    setError('')
    try {
      let transport: Transport
      if (how === 'bluetooth') {
        transport = await openBluetooth(slate => setPhase({ name: 'pairing', slate, how }))
      } else if (how === 'serial') {
        transport = await openSerial()
      } else if (how === 'bridge') {
        transport = await openBridge(bridgeUrl()!, (slate, code) => setPhase({ name: 'pairing', slate, code, how }))
      } else {
        const { DemoTransport, demoSlate } = await loadDemo()
        demoSlate.goOffline()
        const code = String(Math.floor(100000 + Math.random() * 900000))
        setPhase({ name: 'pairing', slate: demoSlate.name, code, how })
        await new Promise(resolve => setTimeout(resolve, 1600))
        transport = new DemoTransport()
      }
      await attach(transport)
    } catch (failure) {
      await link.current?.close()
      link.current = null
      const message = (failure as Error).message ?? String(failure)
      if ((failure as Error).name === 'NotFoundError') setError('No Slate was chosen. Make sure it’s on and showing its name, then try again.')
      else if ((failure as Error).name === 'SecurityError') setError('The browser blocked the connection. Use the button again.')
      else if (failure instanceof NetworkError) setError(DROPPED)
      else setError(failure instanceof SetupError ? message : `Couldn’t connect: ${message}`)
      setPhase({ name: 'connect' })
    }
  }

  const reopen = async () => {
    if (!device) return
    setError('')
    setPhase({ name: 'reopening' })
    let reopened = false
    try {
      if (device.online) {
        await api.reopenSetup(device.id)
        reopened = true
      }
    } catch (failure) {
      setError((failure as Error).message)
    }
    const hotspotOnly = abilities ? !abilities.bluetooth && !abilities.serial && !bridgeUrl() : false
    let finished = false
    const done = () => {
      if (finished) return
      finished = true
      unsubscribe()
      clearTimeout(timer)
      if (reopened && hotspotOnly) {
        void startHotspot(true)
        return
      }
      setPhase(current => current.name === 'reopening' ? { name: 'connect' } : current)
    }
    const unsubscribe = reopened
      ? events.subscribe(event => {
          if (event.type === 'device' && event.device_id === device.id && !event.online) {
            setTimeout(done, 400)
          }
        })
      : () => {}
    const timer = setTimeout(done, !device.online ? 0 : isDemoHardware(device.hardware_id) ? 1500 : 6000)
  }

  const join = async (choice: Choice) => {
    const current = link.current
    if (!current) return
    setError('')
    setPhase({ name: 'joining', network: choice.name, step: 'joining' })
    try {
      if (choice.ca) await current.certificate(choice.ca)
      const result = await current.join(choice.request, step => setPhase(now => now.name === 'joining' ? { ...now, step } : now))
      if (!result.ok) {
        setPhase({ name: 'wifi', failed: { name: choice.name, reason: result.reason === 'portal' ? 'refused' : result.reason, detail: result.detail } })
        return
      }
      if (result.portal) {
        setPhase({ name: 'portal', network: choice.name })
        return
      }
      if (!result.internet) {
        setPhase({ name: 'unreached', network: choice.name, internet: false })
        return
      }
      setPhase({ name: 'reaching', network: choice.name, since: Date.now() })
    } catch (failure) {
      setPhase({ name: 'wifi', failed: { name: choice.name, reason: 'timeout', detail: (failure as Error).message } })
    }
  }

  const [tone, word] = stages[phase.name]
  const steps = wifiOnly ? 4 : 5
  return (
    <>
      <Label tone={tone}>Step {Math.min(progress[phase.name], steps)} of {steps} <span className="dim">{word}</span></Label>
      {phase.name === 'connect' && (
        <Connect
          abilities={abilities}
          wifiOnly={wifiOnly}
          device={device}
          offline={offline}
          onConnect={connect}
          onHotspot={() => void startHotspot()}
          onReopen={reopen}
          bridge={Boolean(bridgeUrl())}
        />
      )}
      {phase.name === 'reopening' && (
        <>
          <h1>Slate is restarting into setup</h1>
          <p className="quiet">It keeps its Wi-Fi until a new one works. Connect when it shows a pairing code.</p>
        </>
      )}
      {phase.name === 'hotspot' && (
        <>
          <h1>{wifiOnly ? `Join ${device?.name ?? 'Slate'}’s ` : 'Set up over Slate '}<span className="nowrap">Wi-Fi</span></h1>
          <p className="quiet">
            {wifiOnly
              ? 'Join Slate’s temporary Wi-Fi network from your phone to pick a new Wi-Fi network.'
              : 'Slate creates a private temporary Wi-Fi network so you can finish setup right from your phone.'}
          </p>
          {!wifiOnly && phase.claim && !phase.expired && (
            <div className="bundle-box">
              <p className="mono status" style={{ marginBottom: '0.25rem' }}>
                <span aria-hidden="true" className="dot working" />
                <span>One-time setup code</span>
              </p>
              <p className="bundle-code">{phase.claim.bundle}</p>
              <div className="actions" style={{ marginTop: '1rem' }}>
                <button type="button" className="pill solid" onClick={() => void copyBundle(phase.claim!.bundle)}>
                  {copied ? 'Copied' : 'Copy setup code'}
                </button>
              </div>
            </div>
          )}
          {!wifiOnly && !phase.claim && !phase.expired && <p className="quiet">Creating your one-time setup code…</p>}
          {!wifiOnly && phase.expired && (
            <div className="note bad" role="alert">
              <p><strong>This setup code expired.</strong> Make a fresh code to continue.</p>
              <div className="actions" style={{ marginTop: '1rem' }}>
                <button type="button" className="pill solid" onClick={() => void startHotspot()}>Make a new setup code</button>
              </div>
            </div>
          )}
          <ol className="howto" style={{ marginTop: '1.25rem' }}>
            {!wifiOnly && <li>Tap <strong>Copy setup code</strong> above.</li>}
            <li>Open <strong>Settings</strong>, then <strong>Wi-Fi</strong>, and join <strong>Slate-XXXX</strong> using the 8-digit code shown on Slate’s screen.</li>
            <li>{wifiOnly ? 'On the Slate setup page that opens, choose your new Wi-Fi network.' : 'On the Slate setup page that opens, paste the setup code and choose your Wi-Fi network.'}</li>
            <li>Return here. This screen continues automatically once Slate is online.</li>
          </ol>
          <p className="hint" style={{ marginTop: '1rem' }}>If the setup page does not pop up automatically, open <strong>http://192.168.4.1</strong> in {abilities?.ios ? 'Safari' : 'your browser'}.</p>
          <div className="actions">
            {wifiOnly && deviceId && (
              <button
                type="button"
                className="pill solid"
                disabled={offline}
                onClick={async () => {
                  try {
                    const found = await api.device(deviceId)
                    setDevice(found)
                    if (found.online) setPhase({ name: 'finished' })
                    else setError(`${found.name} is still connecting to Wi-Fi. Wait a moment and check again.`)
                  } catch (failure) {
                    setError((failure as Error).message)
                  }
                }}
              >
                Check if Slate is online
              </button>
            )}
            <button
              type="button"
              className="pill"
              onClick={() => {
                if (phase.claim) void api.cancelClaim(phase.claim.id).catch(() => {})
                setPhase({ name: 'connect' })
              }}
            >
              Back
            </button>
            {(!wifiOnly || isDemoHardware(device?.hardware_id)) && (
              <button
                type="button"
                className="text"
                disabled={simulating || (!wifiOnly && !phase.claim)}
                onClick={() => void simulateHotspot(phase.claim)}
              >
                {simulating ? 'Connecting demo Slate…' : 'Simulate Slate Wi-Fi handoff'}
              </button>
            )}
          </div>
        </>
      )}
      {phase.name === 'pairing' && (
        <>
          <h1>Enter the pairing code</h1>
          {phase.how === 'bluetooth' && <p className="quiet">Type the six digits from {phase.slate}’s screen into the box your computer or phone shows. On Android it can be in the notification shade.</p>}
          {phase.how !== 'bluetooth' && phase.code && <><p className="quiet">{phase.slate} shows this code.</p><p className="code">{phase.code.slice(0, 3)} {phase.code.slice(3)}</p></>}
          {phase.how === 'serial' && <p className="quiet">Connected over USB.</p>}
        </>
      )}
      {phase.name === 'linking' && (
        <>
          <h1>Linking {hello?.name ?? 'Slate'} to your account</h1>
          <p className="quiet">Slate makes its own key and keeps it.</p>
        </>
      )}
      {phase.name === 'relink' && (
        <>
          <h1>{phase.slateName ?? hello?.name ?? 'This Slate'} is already on your account</h1>
          <p className="quiet">Link it again only if you meant to, such as after a reset. The old link stops working.</p>
          <div className="actions">
            <button type="button" className="pill solid" disabled={offline} onClick={() => void relink(phase)}>Link it again</button>
            <button type="button" className="pill" onClick={() => void cancelRelink(phase)}>Cancel</button>
          </div>
        </>
      )}
      {phase.name === 'wifi' && active && (
        <>
          <h1>Choose Slate’s <span className="nowrap">Wi-Fi</span></h1>
          <Suspense fallback={<p className="quiet">{scanIntro(hello?.name ?? 'Slate', undefined, true)}</p>}>
            <WifiStep link={active} slateName={hello?.name ?? 'Slate'} initialScan={initialScan} busy={false} failed={phase.failed} onJoin={choice => void join(choice)} />
          </Suspense>
        </>
      )}
      {(phase.name === 'joining' || phase.name === 'reaching') && (
        <>
          <h1>Connecting to {phase.network}</h1>
          <p className="quiet">This takes up to a minute.</p>
          <ul className="steps">
            <li data-state={phase.name === 'joining' && phase.step === 'joining' ? 'now' : 'done'}><span className="dot" />Joining {phase.network}</li>
            <li data-state={phase.name === 'reaching' || phase.step === 'online' || phase.step === 'done' ? 'done' : phase.step === 'joined' ? 'now' : 'later'}><span className="dot" />Checking the internet</li>
            <li data-state={phase.name === 'reaching' ? 'now' : 'later'}><span className="dot" />Reaching your Slate service</li>
          </ul>
        </>
      )}
      {phase.name === 'unreached' && (
        <>
          <h1>{phase.internet ? 'Slate can’t reach its service' : `${phase.network} has no internet`}</h1>
          <p className="quiet">{phase.internet ? 'Some networks block devices like Slate. Look at Slate’s screen for the reason. A phone hotspot usually works.' : 'Slate joined it, but nothing gets through. Check that the router is online, or use a phone hotspot.'}</p>
          <div className="actions">
            {phase.internet && <button type="button" className="pill solid" disabled={offline} onClick={() => setPhase({ name: 'reaching', network: phase.network, since: Date.now() })}>Check again</button>}
            <button type="button" className={phase.internet ? 'pill' : 'pill solid'} onClick={() => setPhase(active && !active.closed ? { name: 'wifi' } : { name: 'connect' })}>Pick another network</button>
          </div>
        </>
      )}
      {phase.name === 'portal' && (
        <>
          <h1>{phase.network} needs a sign-in page</h1>
          <p className="quiet">It wants a web sign-in first, and Slate has no browser.</p>
          {hello?.mac && <p className="quiet">If the network registers devices, use Slate’s Wi-Fi address <span className="mono" style={{ color: 'var(--ink)' }}>{hello.mac}</span></p>}
          <div className="actions"><button type="button" className="pill solid" onClick={() => setPhase(active && !active.closed ? { name: 'wifi' } : { name: 'connect' })}>Pick another network</button></div>
        </>
      )}
      {phase.name === 'home' && device && (
        <Suspense fallback={null}>
          <HomeStep
            title={`Where does ${device.name} live?`}
            intro="Slate uses its home for the weather, the time and places nearby, unless you name somewhere else. You can change it later."
            current={device.home}
            offline={offline}
            saveLabel="Save and continue"
            onSave={async place => {
              setDevice(await homeApi.setHome(device.id, place))
              setPhase({ name: 'hello' })
            }}
            onSkip={() => setPhase({ name: 'hello' })}
          />
        </Suspense>
      )}
      {phase.name === 'hello' && device && (
        <Suspense fallback={null}>
          <FirstTurn device={device} offline={offline} onDone={() => setPhase({ name: 'finished' })} />
        </Suspense>
      )}
      {phase.name === 'finished' && (
        <>
          <h1>{device?.name ?? 'Slate'} is ready</h1>
          <p className="quiet">{wifiOnly ? 'It’s back online on its new network.' : 'Hold Slate’s button and ask anything.'}</p>
          <div className="actions"><button type="button" className="pill solid" onClick={() => { location.hash = device ? `#/device/${device.id}` : '#/' }}>Done</button></div>
        </>
      )}
      {error && <p className="error" role="alert">{error}</p>}
    </>
  )
}

function Connect({ abilities, wifiOnly, device, offline, onConnect, onHotspot, onReopen, bridge }: {
  abilities?: Support
  wifiOnly: boolean
  device?: Device
  offline: boolean
  onConnect: (how: Transport['kind']) => void
  onHotspot: () => void
  onReopen: () => void
  bridge: boolean
}) {
  if (!abilities) return null
  const noDirectRadio = !abilities.bluetooth && !abilities.serial
  const needsLink = !wifiOnly && offline
  const reachable = Boolean(device?.online) && !offline
  const primary = primaryWay({ reopen: wifiOnly && reachable, bridge, bluetooth: abilities.bluetooth, serial: abilities.serial })
  const pill = (way: Way) => way === primary ? 'pill solid' : 'pill'
  return (
    <>
      {wifiOnly ? (
        <>
          <h1>Change {device?.name ?? 'Slate'}’s <span className="nowrap">Wi-Fi</span></h1>
          {reachable
            ? <p className="quiet">Slate restarts into setup and shows its setup code.</p>
            : <p className="quiet">Hold Slate’s BOOT button for five seconds, until it shows its setup code.</p>}
          {reachable && <div className="actions"><button type="button" className={pill('reopen')} onClick={onReopen}>Open setup on Slate</button></div>}
        </>
      ) : (
        <>
          <h1>Connect to your Slate</h1>
          <p className="quiet">Turn Slate on and keep it close. Its screen shows its name and setup code.</p>
        </>
      )}
      {noDirectRadio && (
        <div className="note">
          <p><strong>Use Slate’s temporary Wi-Fi.</strong> {abilities.ios ? 'iPhone and iPad browsers cannot talk to Bluetooth directly, so Slate opens its own password-protected setup Wi-Fi right from your phone.' : 'This browser has no Web Bluetooth or Web Serial, so you can connect directly over Slate’s setup Wi-Fi instead.'}</p>
        </div>
      )}
      <div className="actions">
        {bridge && <button type="button" className={pill('bridge')} disabled={needsLink} onClick={() => onConnect('bridge')}>Pair simulated Slate</button>}
        {abilities.bluetooth && <button type="button" className={pill('bluetooth')} disabled={needsLink} onClick={() => onConnect('bluetooth')}>Pair Bluetooth</button>}
        {abilities.serial && <button type="button" className={pill('serial')} disabled={needsLink} onClick={() => onConnect('serial')}>Use a USB cable</button>}
        <button type="button" className={pill('hotspot')} disabled={needsLink} onClick={onHotspot}>
          Set up over Slate Wi-Fi
        </button>
      </div>
      {(!wifiOnly || isDemoHardware(device?.hardware_id)) && (
        <p style={{ marginTop: '1.5rem' }}>
          <button type="button" className="text" disabled={needsLink} onClick={() => onConnect('demo')}>
            {wifiOnly ? 'Connect the demo Slate' : 'Try it with a demo Slate'}
          </button>
        </p>
      )}
    </>
  )
}
