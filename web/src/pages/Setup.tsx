import { useEffect, useRef, useState } from 'react'
import { ApiError, api, type Device } from '../api.ts'
import { DemoTransport, demoSlate } from '../setup/demo.ts'
import { SlateLink, SetupError, type JoinStep } from '../setup/link.ts'
import type { Hello } from '../setup/protocol.ts'
import { openBluetooth, openBridge, openSerial, support, type Support, type Transport } from '../setup/transports.ts'
import { WifiStep, type Choice, type Failure } from '../setup/WifiStep.tsx'
import { Stage, type Tone } from '../ui/Orb.tsx'
import { FirstTurn } from './FirstTurn.tsx'

type Phase =
  | { name: 'connect' }
  | { name: 'reopening' }
  | { name: 'pairing'; slate: string; code?: string; how: Transport['kind'] }
  | { name: 'linking' }
  | { name: 'relink'; verifier: string; hardwareId: string }
  | { name: 'wifi'; failed?: Failure }
  | { name: 'joining'; network: string; step: JoinStep }
  | { name: 'reaching'; network: string; since: number }
  | { name: 'unreached'; network: string; internet: boolean }
  | { name: 'portal'; network: string }
  | { name: 'hello' }
  | { name: 'finished' }

const ONLINE_WAIT_MS = 90_000
const stages: Record<Phase['name'], [Tone, string, 'breathing' | 'busy' | 'still']> = {
  connect: ['idle', 'SETUP', 'breathing'],
  reopening: ['thinking', 'RESTARTING', 'busy'],
  pairing: ['listening', 'PAIRING', 'breathing'],
  linking: ['thinking', 'LINKING', 'busy'],
  relink: ['warning', 'LINKED', 'still'],
  wifi: ['listening', 'WI-FI', 'breathing'],
  joining: ['thinking', 'JOINING', 'busy'],
  reaching: ['thinking', 'CONNECTING', 'busy'],
  unreached: ['warning', 'NO SERVICE', 'still'],
  portal: ['warning', 'SIGN-IN PAGE', 'still'],
  hello: ['done', 'ONLINE', 'breathing'],
  finished: ['done', 'ALL SET', 'still'],
}
const progress: Record<Phase['name'], number> = {
  connect: 0, reopening: 0, pairing: 0, linking: 0, relink: 0, wifi: 1, joining: 2, reaching: 2, unreached: 2, portal: 2, hello: 3, finished: 4,
}

function Steps({ at, wifiOnly }: { at: number; wifiOnly: boolean }) {
  const names = wifiOnly ? ['Connect', 'Wi-Fi', 'Online', 'Done'] : ['Connect', 'Wi-Fi', 'Online', 'Say hello']
  return (
    <div className="steps"><ol>
      {names.map((name, index) => <li key={name} data-state={index < at ? 'done' : index === at ? 'now' : 'later'}>{name}</li>)}
    </ol></div>
  )
}

const LOCAL = ['127.0.0.1', 'localhost']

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

export function Setup({ deviceId }: { deviceId?: string }) {
  const wifiOnly = Boolean(deviceId)
  const [phase, setPhase] = useState<Phase>({ name: 'connect' })
  const [abilities, setAbilities] = useState<Support>()
  const [error, setError] = useState('')
  const [device, setDevice] = useState<Device>()
  const [hello, setHello] = useState<Hello>()
  const link = useRef<SlateLink | null>(null)
  const [active, setActive] = useState<SlateLink>()
  const phaseRef = useRef(phase)
  useEffect(() => { phaseRef.current = phase }, [phase])

  useEffect(() => { void support().then(setAbilities) }, [])
  useEffect(() => {
    if (!deviceId || phase.name !== 'connect') return
    let live = true
    const load = () => api.device(deviceId).then(found => live && setDevice(found)).catch(failure => live && setError(String(failure.message)))
    void load()
    const timer = setInterval(load, 3000)
    return () => { live = false; clearInterval(timer) }
  }, [deviceId, phase.name])
  useEffect(() => () => { void link.current?.close() }, [])

  useEffect(() => {
    if (phase.name !== 'reaching' || !device) return
    let live = true
    const check = async () => {
      if (!live) return
      try {
        const found = await api.device(device.id)
        if (!live) return
        if (found.online) {
          setDevice(found)
          setPhase(wifiOnly ? { name: 'finished' } : { name: 'hello' })
          return
        }
      } catch (failure) {
        console.warn('slate.setup: device check failed', failure)
      }
      if (Date.now() - phase.since > ONLINE_WAIT_MS) setPhase({ name: 'unreached', network: phase.network, internet: true })
      else timer = setTimeout(check, 1500)
    }
    let timer = setTimeout(check, 800)
    return () => { live = false; clearTimeout(timer) }
  }, [phase, device, wifiOnly])

  const attach = async (transport: Transport) => {
    const current = new SlateLink(transport)
    link.current = current
    setActive(current)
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
      const { origin } = await api.service()
      const linked = await current.link(origin)
      try {
        setDevice(await api.register(linked.verifier, linked.hardwareId, info.name))
      } catch (failure) {
        if (failure instanceof ApiError && failure.status === 409 && failure.message === 'already_linked') {
          setPhase({ name: 'relink', ...linked })
          return
        }
        throw failure
      }
    }
    setPhase({ name: 'wifi' })
  }

  const relink = async (verifier: string, hardwareId: string) => {
    try {
      setDevice(await api.register(verifier, hardwareId, hello?.name ?? 'Slate', true))
      setPhase({ name: 'wifi' })
    } catch (failure) {
      setError((failure as Error).message)
    }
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
      else setError(failure instanceof SetupError ? message : `Couldn’t connect: ${message}`)
      setPhase({ name: 'connect' })
    }
  }

  const reopen = async () => {
    if (!device) return
    setError('')
    setPhase({ name: 'reopening' })
    try {
      if (device.online) await api.reopenSetup(device.id)
    } catch (failure) {
      setError((failure as Error).message)
    }
    setTimeout(() => setPhase(current => current.name === 'reopening' ? { name: 'connect' } : current), !device.online ? 0 : device.hardware_id === demoSlate.hardwareId ? 1500 : 9000)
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

  const [tone, word, motion] = stages[phase.name]
  return (
    <>
      <Stage tone={tone} word={word} motion={motion} />
      <Steps at={progress[phase.name]} wifiOnly={wifiOnly} />
      {phase.name === 'connect' && (
        <Connect
          abilities={abilities}
          wifiOnly={wifiOnly}
          device={device}
          onConnect={connect}
          onReopen={reopen}
          bridge={Boolean(bridgeUrl())}
        />
      )}
      {phase.name === 'reopening' && (
        <>
          <h1>Slate is restarting into setup</h1>
          <p>It keeps its current Wi-Fi until the new one works. When its screen shows a pairing code, connect.</p>
        </>
      )}
      {phase.name === 'pairing' && (
        <>
          <h1>Type the code from Slate’s screen</h1>
          {phase.how === 'bluetooth' && <p>Your computer or phone asks for a code to pair with {phase.slate}. Type the six digits Slate shows. On Android the request can appear in the notification shade, and on a Mac the box can open behind this window.</p>}
          {phase.how !== 'bluetooth' && phase.code && <><p>{phase.slate} shows this code, and this page pairs with it for you.</p><p className="code">{phase.code.slice(0, 3)} {phase.code.slice(3)}</p></>}
          {phase.how === 'serial' && <p>Connected over USB.</p>}
        </>
      )}
      {phase.name === 'linking' && (
        <>
          <h1>Linking {hello?.name ?? 'Slate'} to your account</h1>
          <p>Slate makes its own key and keeps it. This page only sees a fingerprint of it.</p>
        </>
      )}
      {phase.name === 'relink' && (
        <>
          <h1>{hello?.name ?? 'This Slate'} is already on your account</h1>
          <p>Link it again only if you’re setting up this Slate on purpose, such as after a reset. Its old link stops working at once.</p>
          <div className="actions">
            <button className="primary" onClick={() => void relink(phase.verifier, phase.hardwareId)}>Link it again</button>
            <button className="link" onClick={() => { void link.current?.close(); location.hash = '#/' }}>Cancel</button>
          </div>
        </>
      )}
      {phase.name === 'wifi' && active && (
        <>
          <h1>Choose Slate’s Wi-Fi</h1>
          <p>{hello?.name ?? 'Slate'} found these networks. It keeps its current one until the new one works.</p>
          <WifiStep link={active} busy={false} failed={phase.failed} onJoin={choice => void join(choice)} />
        </>
      )}
      {(phase.name === 'joining' || phase.name === 'reaching') && (
        <>
          <h1>Connecting to {phase.network}</h1>
          <p>Slate’s screen shows the same progress.</p>
          <ul className="check">
            <li data-state={phase.name === 'joining' && phase.step === 'joining' ? 'now' : 'done'}><span className="dot" />Joining {phase.network}</li>
            <li data-state={phase.name === 'reaching' || phase.step === 'online' || phase.step === 'done' ? 'done' : phase.step === 'joined' ? 'now' : 'later'}><span className="dot" />Checking the internet</li>
            <li data-state={phase.name === 'reaching' ? 'now' : 'later'}><span className="dot" />Reaching your Slate service</li>
          </ul>
        </>
      )}
      {phase.name === 'unreached' && (
        <>
          <h1>{phase.internet ? `Slate joined ${phase.network} but can’t reach your Slate service` : `${phase.network} has no internet right now`}</h1>
          <p>{phase.internet ? 'Some networks block devices like Slate. Look at Slate’s screen for the reason. A phone hotspot usually works.' : 'Slate joined it, but nothing gets through. Check that the router is online, or use a phone hotspot.'}</p>
          <div className="actions">
            {phase.internet && <button className="primary" onClick={() => setPhase({ name: 'reaching', network: phase.network, since: Date.now() })}>Check again</button>}
            <button className={phase.internet ? 'quiet' : 'primary'} onClick={() => setPhase(active && !active.closed ? { name: 'wifi' } : { name: 'connect' })}>Pick another network</button>
          </div>
        </>
      )}
      {phase.name === 'portal' && (
        <>
          <h1>{phase.network} wants a sign-in page</h1>
          <p>Hotel, café and some campus networks ask you to sign in on a web page first. Slate has no browser, so it can’t.</p>
          {hello?.mac && <p>If the network lets you register a device, use Slate’s Wi-Fi address: <span className="mono">{hello.mac}</span></p>}
          <div className="actions"><button className="primary" onClick={() => setPhase(active && !active.closed ? { name: 'wifi' } : { name: 'connect' })}>Pick another network</button></div>
        </>
      )}
      {phase.name === 'hello' && device && <FirstTurn device={device} onDone={() => setPhase({ name: 'finished' })} />}
      {phase.name === 'finished' && (
        <>
          <h1>{device?.name ?? 'Slate'} is ready</h1>
          <p>{wifiOnly ? 'It’s back online on its new network.' : 'Hold Slate’s button and ask anything. You can change its Wi-Fi or remove it from your account any time.'}</p>
          <div className="actions"><button className="primary" onClick={() => { location.hash = device ? `#/device/${device.id}` : '#/' }}>Done</button></div>
        </>
      )}
      {error && <p className="error" role="alert">{error}</p>}
    </>
  )
}

function Connect({ abilities, wifiOnly, device, onConnect, onReopen, bridge }: {
  abilities?: Support
  wifiOnly: boolean
  device?: Device
  onConnect: (how: Transport['kind']) => void
  onReopen: () => void
  bridge: boolean
}) {
  if (!abilities) return null
  const none = !abilities.bluetooth && !abilities.serial
  return (
    <>
      {wifiOnly ? (
        <>
          <h1>Change {device?.name ?? 'Slate'}’s Wi-Fi</h1>
          {device?.online
            ? <p>Slate needs to open Bluetooth setup first. It restarts and shows a pairing code, then you connect.</p>
            : <p>Hold the <strong>BOOT</strong> button on Slate for five seconds, until its screen shows a pairing code. Then connect.</p>}
          {device?.online && <div className="actions"><button className="primary" onClick={onReopen}>Open setup on Slate</button></div>}
        </>
      ) : (
        <>
          <h1>Connect to your Slate</h1>
          <p>Turn Slate on and keep it close. Its screen shows its name, such as Slate-4F81.</p>
        </>
      )}
      {none && (
        <div className="callout">
          <p><strong>This browser can’t reach Slate.</strong> {abilities.ios ? 'iPhone and iPad browsers can’t talk to Bluetooth or USB devices from a web page.' : 'It has no Web Bluetooth or Web Serial.'} Open this page in Chrome or Edge on a computer or an Android phone.</p>
          <div className="actions"><button className="quiet" onClick={() => void navigator.clipboard.writeText(location.href)}>Copy this page’s link</button></div>
        </div>
      )}
      <div className="actions">
        {bridge && <button className="primary" onClick={() => onConnect('bridge')}>Pair simulated Slate</button>}
        {abilities.bluetooth && <button className={bridge ? 'quiet' : 'primary'} onClick={() => onConnect('bluetooth')}>Pair Bluetooth</button>}
        {abilities.serial && <button className={abilities.bluetooth || bridge ? 'quiet' : 'primary'} onClick={() => onConnect('serial')}>Use a USB cable</button>}
      </div>
      {abilities.serial && abilities.bluetooth && <p style={{ marginTop: '1rem' }}>Use the cable if Bluetooth won’t pair. Any USB cable that carries data works.</p>}
      {(!wifiOnly || device?.hardware_id === demoSlate.hardwareId) && <p style={{ marginTop: '2rem' }}><button className="link" onClick={() => onConnect('demo')}>{wifiOnly ? 'Connect the demo Slate' : 'Try it with a demo Slate'}</button></p>}
    </>
  )
}
