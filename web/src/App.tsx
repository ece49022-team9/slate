import { useEffect, useState } from 'react'
import { api } from './api.ts'
import { demoSlate } from './setup/demo.ts'
import { Bench } from './pages/Bench.tsx'
import { DevHub } from './pages/DevHub.tsx'
import { DevicePage } from './pages/DevicePage.tsx'
import { Home } from './pages/Home.tsx'
import { Setup } from './pages/Setup.tsx'
import { SignIn } from './pages/SignIn.tsx'

type Route =
  | { page: 'home' }
  | { page: 'setup' }
  | { page: 'device'; id: string }
  | { page: 'wifi'; id: string }
  | { page: 'dev'; tool: 'hub' | 'bench' }

function routeFromLocation(): Route {
  const rawHash = location.hash.replace(/^#\/?/, '').split('?')[0]
  const rawPath = location.pathname.replace(/^\/+/, '')
  const source = rawHash || (rawPath.startsWith('dev') ? rawPath : '')
  const parts = source.split('/').filter(Boolean)
  if (parts[0] === 'dev') {
    return { page: 'dev', tool: parts[1] === 'bench' ? 'bench' : 'hub' }
  }
  if (parts[0] === 'setup') return { page: 'setup' }
  if (parts[0] === 'device' && parts[1]) {
    return parts[2] === 'wifi' ? { page: 'wifi', id: parts[1] } : { page: 'device', id: parts[1] }
  }
  return { page: 'home' }
}

export default function App() {
  const [signedIn, setSignedIn] = useState<boolean>()
  const [error, setError] = useState('')
  const [where, setWhere] = useState(() => routeFromLocation())
  const isDev = where.page === 'dev'

  useEffect(() => {
    const signedOut = () => setSignedIn(false)
    window.addEventListener('slate-signed-out', signedOut)
    return () => window.removeEventListener('slate-signed-out', signedOut)
  }, [])

  useEffect(() => {
    const changed = () => setWhere(routeFromLocation())
    window.addEventListener('hashchange', changed)
    window.addEventListener('popstate', changed)
    return () => {
      window.removeEventListener('hashchange', changed)
      window.removeEventListener('popstate', changed)
    }
  }, [])

  useEffect(() => {
    if (isDev) return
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
  }, [isDev])

  return (
    <main>
      <header className="bar mono">
        <a href={isDev ? '#/dev' : '#/'}>{isDev ? 'Slate / Dev' : 'Slate'}</a>
        {isDev ? (
          <nav>
            <a href="#/dev" aria-current={where.tool === 'hub' ? 'page' : undefined}>Tools</a>
            <a href="#/dev/bench" aria-current={where.tool === 'bench' ? 'page' : undefined}>Bench</a>
            <a href="#/">App</a>
          </nav>
        ) : (
          signedIn && where.page !== 'home' && <nav><a href="#/">Your Slates</a></nav>
        )}
      </header>
      {isDev ? (
        where.tool === 'bench' ? <Bench /> : <DevHub />
      ) : (
        <div className="column">
          {signedIn === false && <SignIn error={error} />}
          {signedIn && where.page === 'home' && <Home />}
          {signedIn && where.page === 'setup' && <Setup key="setup" />}
          {signedIn && where.page === 'wifi' && <Setup key={`wifi-${where.id}`} deviceId={where.id} />}
          {signedIn && where.page === 'device' && <DevicePage id={where.id} />}
        </div>
      )}
    </main>
  )
}
