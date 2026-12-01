import { useEffect, useState } from 'react'
import { api, type Device } from '../api.ts'
import { Stage } from '../ui/Orb.tsx'
import { seen } from '../seen.ts'

export function Home() {
  const [devices, setDevices] = useState<Device[]>()
  const [error, setError] = useState('')

  useEffect(() => {
    let live = true
    const load = () => api.devices().then(found => { if (live) setDevices(found) }).catch(failure => setError(String(failure.message ?? failure)))
    load()
    const timer = setInterval(load, 5000)
    return () => { live = false; clearInterval(timer) }
  }, [])

  if (!devices) return error ? <p className="error" role="alert">{error}</p> : null
  const online = devices.some(device => device.online)
  if (devices.length === 0) {
    return (
      <>
        <Stage tone="idle" word="NEW SLATE" />
        <h1>Set up your Slate</h1>
        <p>Turn Slate on. It shows its name and waits for you. Setup takes about two minutes: pair it, pick its Wi-Fi, then say hello.</p>
        <div className="actions"><button className="primary" onClick={() => { location.hash = '#/setup' }}>Set up a Slate</button></div>
      </>
    )
  }
  return (
    <>
      <Stage tone={online ? 'done' : 'offline'} word={online ? 'ONLINE' : 'OFFLINE'} motion={online ? 'breathing' : 'still'} />
      <h1>Your Slates</h1>
      <ul className="list">
        {devices.map(device => (
          <li key={device.id}>
            <a className="row" href={`#/device/${device.id}`}>
              <span className="grow">{device.name}</span>
              <span className={`status note ${device.online ? 'online' : ''}`}>{seen(device)}</span>
            </a>
          </li>
        ))}
      </ul>
      <div className="actions"><button className="quiet" onClick={() => { location.hash = '#/setup' }}>Set up another Slate</button></div>
      {error && <p className="error" role="alert">{error}</p>}
    </>
  )
}
