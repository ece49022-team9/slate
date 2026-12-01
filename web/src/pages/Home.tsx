import { useEffect, useState } from 'react'
import { api, type Device } from '../api.ts'
import { Label } from '../ui/Label.tsx'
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
        <Label tone="idle">New Slate</Label>
        <h1>Set up your Slate</h1>
        <p className="quiet">Turn Slate on and keep it nearby. It takes about two minutes.</p>
        <div className="actions"><button className="pill solid" onClick={() => { location.hash = '#/setup' }}>Set up a Slate</button></div>
      </>
    )
  }
  return (
    <>
      <Label tone={online ? 'good' : 'off'}>{devices.length} {devices.length === 1 ? 'Slate' : 'Slates'} <span className="dim">{devices.filter(device => device.online).length} online</span></Label>
      <h1>Your Slates</h1>
      <ul className="tiles">
        {devices.map(device => (
          <li key={device.id}>
            <a className="tile" href={`#/device/${device.id}`}>
              <span aria-hidden="true" className={`dot ${device.online ? 'good' : 'off'}`} />
              <span className="grow">{device.name}</span>
              <span className="meta">{seen(device)}</span>
            </a>
          </li>
        ))}
      </ul>
      <div className="actions"><button className="pill" onClick={() => { location.hash = '#/setup' }}>Set up another Slate</button></div>
      {error && <p className="error" role="alert">{error}</p>}
    </>
  )
}
