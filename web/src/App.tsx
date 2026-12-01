import { useEffect, useState } from 'react'
import { api } from './api.ts'
import { demoSlate } from './setup/demo.ts'
import { DevicePage } from './pages/DevicePage.tsx'
import { Home } from './pages/Home.tsx'
import { Setup } from './pages/Setup.tsx'
import { SignIn } from './pages/SignIn.tsx'
import { Talk } from './pages/Talk.tsx'
import { Orb } from './ui/Orb.tsx'

type Route = { page: 'home' } | { page: 'setup' } | { page: 'device'; id: string } | { page: 'wifi'; id: string } | { page: 'talk' }

function route(hash: string): Route {
  const parts = hash.replace(/^#\/?/, '').split('/')
  if (parts[0] === 'setup') return { page: 'setup' }
  if (parts[0] === 'talk') return { page: 'talk' }
  if (parts[0] === 'device' && parts[1]) return parts[2] === 'wifi' ? { page: 'wifi', id: parts[1] } : { page: 'device', id: parts[1] }
  return { page: 'home' }
}

export default function App() {
  const [signedIn, setSignedIn] = useState<boolean>()
  const [error, setError] = useState('')
  const [where, setWhere] = useState(() => route(location.hash))

  useEffect(() => {
    const signedOut = () => setSignedIn(false)
    window.addEventListener('slate-signed-out', signedOut)
    return () => window.removeEventListener('slate-signed-out', signedOut)
  }, [])

  useEffect(() => {
    const changed = () => setWhere(route(location.hash))
    window.addEventListener('hashchange', changed)
    return () => window.removeEventListener('hashchange', changed)
  }, [])

  useEffect(() => {
    const check = async () => {
      const invite = new URLSearchParams(location.hash.replace(/^#/, '')).get('invite')
      if (invite) {
        history.replaceState(null, '', `${location.pathname}${location.search}#/`)
        setWhere({ page: 'home' })
        try {
          await api.signIn(invite)
          setError('')
        } catch (failure) {
          setError(`That setup link didn’t work: ${(failure as Error).message}`)
        }
      }
      const owner = (await api.owner()).signed_in
      setSignedIn(owner)
      if (owner && demoSlate.token && demoSlate.origin === location.origin) demoSlate.goOnline()
    }
    const run = () => check().catch(failure => {
      setError(`Can’t reach your Slate service: ${(failure as Error).message}`)
      setSignedIn(false)
    })
    void run()
    const invited = () => { if (location.hash.includes('invite=')) void run() }
    window.addEventListener('hashchange', invited)
    return () => window.removeEventListener('hashchange', invited)
  }, [])

  const tab = where.page === 'talk' ? 'talk' : 'slates'
  return (
    <main>
      <header className="top">
        <a className="brand" href="#/"><Orb tone="idle" size={18} motion="still" />Slate</a>
        {signedIn && (
          <nav className="nav">
            <a href="#/" aria-current={tab === 'slates' ? 'page' : undefined}>Slates</a>
            <a href="#/talk" aria-current={tab === 'talk' ? 'page' : undefined}>Talk</a>
          </nav>
        )}
      </header>
      {signedIn === false && <SignIn error={error} />}
      {signedIn && where.page === 'home' && <Home />}
      {signedIn && where.page === 'setup' && <Setup key="setup" />}
      {signedIn && where.page === 'wifi' && <Setup key={`wifi-${where.id}`} deviceId={where.id} />}
      {signedIn && where.page === 'device' && <DevicePage id={where.id} />}
      {signedIn && where.page === 'talk' && <Talk />}
    </main>
  )
}
