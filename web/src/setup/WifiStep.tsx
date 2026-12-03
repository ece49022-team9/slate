import { useEffect, useRef, useState, type FormEvent } from 'react'
import { type Eduroam, type Institution } from '../api.ts'
import { api } from '../deviceApi.ts'
import { Lock, Signal } from '../ui/Signal.tsx'
import { scanIntro, serverNameProblem } from './hints.ts'
import type { SlateLink } from './link.ts'
import { failureText, type JoinFailure, type JoinRequest, type Network, type Security } from './protocol.ts'

const eduroamCache = new Map<string, Eduroam>()

export type Choice = { request: JoinRequest; name: string; ca?: string }
export type Failure = { name: string; reason: JoinFailure | 'disconnected' | 'refused'; detail: string }

const remedy: Record<Failure['reason'], string> = {
  wrong_password: 'Check it and try again. Passwords are case sensitive.',
  not_found: 'Slate only uses 2.4 GHz Wi-Fi. If your router gives its 2.4 GHz band its own name, pick that one, or move Slate closer.',
  rejected: 'Check the username and password. Many schools want the full address, such as name@purdue.edu.',
  weak_signal: 'Move Slate closer to the router or phone, then try again.',
  no_address: 'Try again. If it keeps happening, restart the router or hotspot.',
  timeout: 'Try again. If it keeps happening, restart the router or hotspot.',
  disconnected: 'Slate dropped the connection to this page while joining. Look at its screen for the result.',
  refused: 'Slate couldn’t use those settings.',
}

function describe(security: Security): string {
  if (security === 'open') return 'Open'
  if (security === 'enterprise') return 'Work or school login'
  return ''
}

function realmOf(username: string): string {
  const at = username.lastIndexOf('@')
  return at >= 0 ? username.slice(at + 1).trim().toLowerCase() : ''
}

function Hotspot({ onRescan }: { onRescan: () => void }) {
  const android = /Android/.test(navigator.userAgent)
  const [phone, setPhone] = useState<'iphone' | 'android'>(android ? 'android' : 'iphone')
  return (
    <div className="body">
      <div className="tabs" role="tablist" aria-label="Phone type">
        <button type="button" role="tab" aria-selected={phone === 'iphone'} onClick={() => setPhone('iphone')}>iPhone</button>
        <button type="button" role="tab" aria-selected={phone === 'android'} onClick={() => setPhone('android')}>Android</button>
      </div>
      {phone === 'iphone' ? (
        <ol className="howto">
          <li>Open <strong>Settings</strong>, then <strong>Personal Hotspot</strong>.</li>
          <li>Turn on <strong>Allow Others to Join</strong> and <strong>Maximize Compatibility</strong>. Slate needs 2.4 GHz.</li>
          <li>Stay on that screen. An iPhone only shows its hotspot while that screen is open.</li>
          <li>Scan again here and pick your iPhone’s name from the list.</li>
        </ol>
      ) : (
        <ol className="howto">
          <li>Open <strong>Settings</strong>, then <strong>Network &amp; internet</strong>, then <strong>Hotspot &amp; tethering</strong>.</li>
          <li>Open <strong>Wi-Fi hotspot</strong>, set <strong>AP band</strong> to <strong>2.4 GHz</strong> and security to <strong>WPA2</strong>, then turn it on.</li>
          <li>Scan again here and pick the hotspot name from the list.</li>
        </ol>
      )}
      <p className="quiet" style={{ marginTop: '1rem', fontSize: 16 }}>Slate rejoins the hotspot by itself whenever it’s on.</p>
      <div className="actions"><button type="button" className="pill" onClick={onRescan}>Scan again</button></div>
    </div>
  )
}

function Secret({ id, label, value, onChange, autoComplete }: { id: string; label: string; value: string; onChange: (value: string) => void; autoComplete: string }) {
  const [shown, setShown] = useState(false)
  return (
    <>
      <label htmlFor={id}>{label}</label>
      <div className="field">
        <input id={id} type={shown ? 'text' : 'password'} value={value} autoComplete={autoComplete} spellCheck={false} onChange={event => onChange(event.target.value)} />
        <button type="button" aria-pressed={shown} aria-label={shown ? 'Hide password' : 'Show password'} onClick={() => setShown(!shown)}>{shown ? 'Hide' : 'Show'}</button>
      </div>
    </>
  )
}

function Enterprise({ name, onJoin, busy }: { name: string; onJoin: (choice: Omit<Choice, 'request'> & { request: Omit<JoinRequest, 'ssid'> }) => void; busy: boolean }) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [school, setSchool] = useState<Eduroam>()
  const [looking, setLooking] = useState(false)
  const [search, setSearch] = useState('')
  const [hits, setHits] = useState<Institution[]>([])
  const [advanced, setAdvanced] = useState(false)
  const [anonymous, setAnonymous] = useState('')
  const [domain, setDomain] = useState('')
  const [ca, setCa] = useState('')
  const [lookupError, setLookupError] = useState('')
  const realm = realmOf(username)
  const realmValid = /^[a-z0-9-]+(\.[a-z0-9-]+)+$/.test(realm)
  const shownSchool = realmValid || school?.found ? school : undefined
  const shownHits = search.trim().length < 3 ? [] : hits

  const adopt = (found: Eduroam | undefined) => {
    setSchool(found)
    if (found?.supported) {
      setAnonymous(found.anonymous_identity ?? '')
      setDomain(found.server_domain ?? '')
      setCa(found.ca_pem ?? '')
    }
  }

  useEffect(() => {
    if (!/^[a-z0-9-]+(\.[a-z0-9-]+)+$/.test(realm)) return
    const cached = eduroamCache.get(realm)
    if (cached) {
      const id = setTimeout(() => {
        adopt(cached)
        setLookupError('')
      }, 0)
      return () => clearTimeout(id)
    }
    let live = true
    const timer = setTimeout(() => {
      setLooking(true)
      api.eduroam(realm).then(found => {
        if (!live) return
        eduroamCache.set(realm, found)
        adopt(found)
        setLookupError('')
      }).catch(error => live && setLookupError(String(error.message))).finally(() => live && setLooking(false))
    }, 150)
    return () => { live = false; clearTimeout(timer) }
  }, [realm])

  useEffect(() => {
    if (search.trim().length < 3) return
    let live = true
    const timer = setTimeout(() => {
      api.institutions(search).then(found => live && setHits(found.institutions)).catch(error => live && setLookupError(String(error.message)))
    }, 120)
    return () => { live = false; clearTimeout(timer) }
  }, [search])

  const choose = async (institution: Institution) => {
    setSearch('')
    setHits([])
    setLooking(true)
    try {
      adopt(await api.institution(institution.id))
    } catch (error) {
      setLookupError(String((error as Error).message))
    } finally {
      setLooking(false)
    }
  }

  const domainProblem = serverNameProblem(domain, ca)

  const submit = (event: FormEvent) => {
    event.preventDefault()
    onJoin({
      name,
      ca: ca || undefined,
      request: {
        password,
        identity: username.trim(),
        anonymousIdentity: anonymous.trim() || undefined,
        serverDomain: domain.trim() || undefined,
      },
    })
  }

  return (
    <form onSubmit={submit}>
      <label htmlFor="identity">Username</label>
      <input id="identity" value={username} autoComplete="username" spellCheck={false} placeholder="name@school.edu" onChange={event => setUsername(event.target.value)} />
      <Secret id="eap-password" label="Password" value={password} onChange={setPassword} autoComplete="current-password" />
      {looking && <p style={{ marginTop: '0.8rem' }}>Looking up your school…</p>}
      {!looking && shownSchool?.supported && (
        <div className="note"><p>Found <strong>{shownSchool.institution}</strong>. Slate will check that the network is really {shownSchool.server_domain || 'your school'} before sending your password.</p></div>
      )}
      {!looking && shownSchool && !shownSchool.supported && (
        <div className="note"><p>{shownSchool.found ? `${shownSchool.institution} uses a sign-in method Slate doesn’t support yet.` : 'Your school isn’t in the eduroam directory, so Slate can’t check the network’s certificate.'} It will still join, but a look-alike network nearby could catch your password. A phone hotspot avoids that.</p></div>
      )}
      {!looking && realm && shownSchool && !shownSchool.found && (
        <>
          <label htmlFor="school">Find your school instead</label>
          <input id="school" value={search} placeholder="School name" onChange={event => setSearch(event.target.value)} />
          {shownHits.length > 0 && (
            <ul className="tiles" style={{ marginTop: '0.4rem' }}>
              {shownHits.map(hit => <li key={hit.id}><button type="button" className="tile" onClick={() => void choose(hit)}><span className="grow">{hit.name}</span><span className="meta">{hit.country}</span></button></li>)}
            </ul>
          )}
        </>
      )}
      {lookupError && <p className="error" role="alert">{lookupError}</p>}
      <div className="actions">
        <button type="submit" className="pill solid" disabled={busy || !username.trim() || !password || Boolean(domainProblem)}>Join {name}</button>
        <button type="button" className="text" aria-expanded={advanced} onClick={() => setAdvanced(!advanced)}>{advanced ? 'Hide advanced' : 'Advanced'}</button>
      </div>
      {domainProblem && <p className="error" role="alert">{domainProblem}</p>}
      {advanced && (
        <>
          <label htmlFor="anonymous">Outer identity</label>
          <input id="anonymous" value={anonymous} placeholder="anonymous@school.edu" spellCheck={false} onChange={event => setAnonymous(event.target.value)} />
          <label htmlFor="domain">Server name</label>
          <input id="domain" value={domain} placeholder="radius.school.edu" spellCheck={false} onChange={event => setDomain(event.target.value)} />
          <label htmlFor="ca">CA certificate</label>
          <input id="ca" type="file" accept=".pem,.crt,.cer" onChange={async event => setCa(await event.target.files?.[0]?.text() ?? '')} />
          {ca && <p style={{ marginTop: '0.5rem' }}>Certificate ready, {ca.length} bytes.</p>}
        </>
      )}
    </form>
  )
}

function Personal({ name, security, onJoin, busy }: { name: string; security: Security; onJoin: (password: string) => void; busy: boolean }) {
  const [password, setPassword] = useState('')
  if (security === 'open') {
    return (
      <div className="actions">
        <button type="button" className="pill solid" disabled={busy} onClick={() => onJoin('')}>Join {name}</button>
      </div>
    )
  }
  return (
    <form onSubmit={event => { event.preventDefault(); onJoin(password) }}>
      <Secret id="password" label="Password" value={password} onChange={setPassword} autoComplete="current-password" />
      {password.length > 0 && password.length < 8 && <p className="hint">Wi-Fi passwords are at least 8 characters.</p>}
      <div className="actions"><button type="submit" className="pill solid" disabled={busy || password.length < 8}>Join {name}</button></div>
    </form>
  )
}

function Other({ onJoin, busy }: { onJoin: (choice: Choice) => void; busy: boolean }) {
  const [name, setName] = useState('')
  const [kind, setKind] = useState<'personal' | 'open' | 'enterprise'>('personal')
  const ssid = new TextEncoder().encode(name)
  const valid = ssid.length > 0 && ssid.length <= 32
  return (
    <div className="body">
      <label htmlFor="other-name">Network name</label>
      <input id="other-name" value={name} spellCheck={false} onChange={event => setName(event.target.value)} />
      <div className="tabs" role="tablist" aria-label="Security">
        <button type="button" role="tab" aria-selected={kind === 'personal'} onClick={() => setKind('personal')}>Password</button>
        <button type="button" role="tab" aria-selected={kind === 'enterprise'} onClick={() => setKind('enterprise')}>Work or school</button>
        <button type="button" role="tab" aria-selected={kind === 'open'} onClick={() => setKind('open')}>None</button>
      </div>
      {valid && kind === 'enterprise' && <Enterprise name={name} busy={busy} onJoin={choice => onJoin({ ...choice, request: { ...choice.request, ssid } })} />}
      {valid && kind !== 'enterprise' && <Personal name={name} security={kind === 'open' ? 'open' : 'wpa2'} busy={busy} onJoin={password => onJoin({ name, request: { ssid, password } })} />}
    </div>
  )
}

export function WifiStep({ link, slateName = 'Slate', initialScan, onJoin, busy, failed }: { link: SlateLink; slateName?: string; initialScan?: Promise<Network[]>; onJoin: (choice: Choice) => void; busy: boolean; failed?: Failure }) {
  const [networks, setNetworks] = useState<Network[]>()
  const [scanning, setScanning] = useState(true)
  const [scanId, setScanId] = useState(0)
  const [error, setError] = useState('')
  const [open, setOpen] = useState('')
  const consumedInitial = useRef(false)

  useEffect(() => {
    let live = true
    const promise = !consumedInitial.current && scanId === 0 && !failed && initialScan
      ? (consumedInitial.current = true, initialScan)
      : link.scan()
    promise
      .then(found => {
        if (!live) return
        setNetworks(found)
        setError('')
        if (failed) {
          const match = found.find(network => network.name === failed.name)
          setOpen(match ? `${match.name}|${match.security}` : 'other')
        }
      })
      .catch(failure => {
        if (!live) return
        setError(`Slate couldn’t scan: ${(failure as Error).message}`)
      })
      .finally(() => {
        if (live) setScanning(false)
      })
    return () => { live = false }
  }, [link, failed, scanId, initialScan])

  const rescan = () => {
    setScanning(true)
    setError('')
    setScanId(id => id + 1)
  }

  const intro = scanIntro(slateName, networks?.length, scanning)
  const toggle = (key: string) => setOpen(open === key ? '' : key)
  const problem = (name: string) => failed && failed.name === name && (
    <div className="note bad" role="alert">
      <p><strong>{failed.reason in failureText ? failureText[failed.reason as JoinFailure] : 'Slate couldn’t join.'}</strong> {remedy[failed.reason]}</p>
    </div>
  )

  return (
    <>
      {intro && <p className="quiet">{intro}</p>}
      {error && <p className="error" role="alert">{error}</p>}
      {networks && (
        <ul className="tiles">
          {networks.length === 0 && <li><p className="quiet">No networks found. Move Slate closer to your router, or use your phone’s hotspot.</p></li>}
          {networks.map(network => {
            const key = `${network.name}|${network.security}`
            const expanded = open === key
            return (
              <li key={key} className={expanded ? 'open' : undefined}>
                <button type="button" className="tile" aria-expanded={expanded} onClick={() => toggle(key)}>
                  <Signal rssi={network.rssi} />
                  <span className="grow">{network.name}</span>
                  <span className="meta">{describe(network.security)}</span>
                  {network.security !== 'open' && <Lock />}
                </button>
                {expanded && (
                  <div className="body">
                    {problem(network.name)}
                    {network.security === 'enterprise'
                      ? <Enterprise name={network.name} busy={busy} onJoin={choice => onJoin({ ...choice, request: { ...choice.request, ssid: network.ssid } })} />
                      : <Personal name={network.name} security={network.security} busy={busy} onJoin={password => onJoin({ name: network.name, request: { ssid: network.ssid, password } })} />}
                  </div>
                )}
              </li>
            )
          })}
          <li className={open === 'hotspot' ? 'open' : undefined}>
            <button type="button" className="tile" aria-expanded={open === 'hotspot'} onClick={() => toggle('hotspot')}><span className="grow">Use your phone’s hotspot</span></button>
            {open === 'hotspot' && <Hotspot onRescan={() => { setOpen(''); rescan() }} />}
          </li>
          <li className={open === 'other' ? 'open' : undefined}>
            <button type="button" className="tile" aria-expanded={open === 'other'} onClick={() => toggle('other')}><span className="grow">Other network</span></button>
            {open === 'other' && <>{failed && !networks.some(network => network.name === failed.name) && problem(failed.name)}<Other busy={busy} onJoin={onJoin} /></>}
          </li>
        </ul>
      )}
      {networks && <div className="actions"><button type="button" className="text" disabled={scanning} onClick={rescan}>{scanning ? 'Scanning…' : 'Scan again'}</button></div>}
    </>
  )
}
