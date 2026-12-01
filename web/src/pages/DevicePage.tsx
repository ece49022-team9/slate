import { useEffect, useState } from 'react'
import { api, type Device } from '../api.ts'
import { Label } from '../ui/Label.tsx'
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
      <Label tone={device.online ? 'good' : 'off'}>{seen(device)}</Label>
      {renaming ? (
        <form onSubmit={event => { event.preventDefault(); void rename() }}>
          <label htmlFor="name">Name</label>
          <input id="name" value={name} maxLength={32} autoFocus onChange={event => setName(event.target.value)} />
          <div className="actions">
            <button className="pill solid" disabled={!name.trim()}>Save name</button>
            <button type="button" className="pill" onClick={() => setRenaming(false)}>Cancel</button>
          </div>
        </form>
      ) : (
        <h1>{device.name}</h1>
      )}

      <ul className="tiles">
        <li><button className="tile" onClick={() => { location.hash = `#/device/${device.id}/wifi` }}><span className="grow">Change or add Wi-Fi</span><span className="meta">Up to four networks</span></button></li>
        {!renaming && <li><button className="tile" onClick={() => { setName(device.name); setRenaming(true) }}><span className="grow">Rename</span></button></li>}
        {!confirming && <li><button className="tile danger" onClick={() => setConfirming(true)}><span className="grow">Remove from your account</span></button></li>}
      </ul>
      {confirming && (
        <>
          <p className="quiet" style={{ marginTop: '2rem' }}>{device.name} stops working with your account at once. If it’s online, it forgets its key and waits to be set up again. Its Wi-Fi stays saved.</p>
          <div className="actions">
            <button className="pill solid" style={{ background: 'var(--accent)', borderColor: 'var(--accent)' }} onClick={() => void forget()}>Remove {device.name}</button>
            <button className="pill" onClick={() => setConfirming(false)}>Keep it</button>
          </div>
        </>
      )}
      {error && <p className="error" role="alert">{error}</p>}
    </>
  )
}
