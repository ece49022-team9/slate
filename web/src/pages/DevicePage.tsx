import { useEffect, useState } from 'react'
import { api, type Device } from '../api.ts'
import { Stage } from '../ui/Orb.tsx'
import { seen } from '../seen.ts'

export function DevicePage({ id }: { id: string }) {
  const [device, setDevice] = useState<Device>()
  const [error, setError] = useState('')
  const [name, setName] = useState('')
  const [renaming, setRenaming] = useState(false)
  const [confirming, setConfirming] = useState(false)

  useEffect(() => {
    let live = true
    const load = () => api.device(id).then(found => { if (live) setDevice(found) }).catch(failure => live && setError(String(failure.message)))
    load()
    const timer = setInterval(load, 4000)
    return () => { live = false; clearInterval(timer) }
  }, [id])

  if (!device) return error ? <><h1>This Slate isn’t on your account</h1><p className="error">{error}</p></> : null

  const rename = async () => {
    try {
      setDevice({ ...await api.rename(device.id, name.trim()), online: device.online })
      setRenaming(false)
    } catch (failure) {
      setError((failure as Error).message)
    }
  }

  const forget = async () => {
    try {
      await api.forget(device.id)
      location.hash = '#/'
    } catch (failure) {
      setError((failure as Error).message)
    }
  }

  return (
    <>
      <Stage tone={device.online ? 'done' : 'offline'} word={device.online ? 'ONLINE' : 'OFFLINE'} motion={device.online ? 'breathing' : 'still'} />
      {renaming ? (
        <form onSubmit={event => { event.preventDefault(); void rename() }}>
          <label htmlFor="name">Name</label>
          <input id="name" value={name} maxLength={32} autoFocus onChange={event => setName(event.target.value)} />
          <div className="actions">
            <button className="primary" disabled={!name.trim()}>Save name</button>
            <button type="button" className="link" onClick={() => setRenaming(false)}>Cancel</button>
          </div>
        </form>
      ) : (
        <h1>{device.name} <button className="link" style={{ fontSize: '0.9rem', marginLeft: '0.5rem', fontWeight: 500 }} onClick={() => { setName(device.name); setRenaming(true) }}>Rename</button></h1>
      )}
      <p className={`status ${device.online ? 'online' : ''}`}>{seen(device)}</p>

      <h2>Wi-Fi</h2>
      <p>Move Slate to a new network or add another one, such as your phone’s hotspot. Slate remembers up to four and joins whichever is in range.</p>
      <div className="actions"><button className="quiet" onClick={() => { location.hash = `#/device/${device.id}/wifi` }}>Change or add Wi-Fi</button></div>

      <h2>Talk</h2>
      <p>Hold Slate’s button and ask. To try Slate from this computer instead, use Talk at the top.</p>

      <h2>Remove from your account</h2>
      <p>Slate stops working with your account at once. If it’s online, it also forgets its key and waits to be set up again. Its Wi-Fi stays saved.</p>
      {confirming ? (
        <div className="actions">
          <button className="danger" onClick={() => void forget()}>Remove {device.name}</button>
          <button className="link" onClick={() => setConfirming(false)}>Keep it</button>
        </div>
      ) : (
        <div className="actions"><button className="danger" onClick={() => setConfirming(true)}>Remove this Slate</button></div>
      )}
      {error && <p className="error" role="alert">{error}</p>}
    </>
  )
}
