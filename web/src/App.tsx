import { lazy, Suspense, useCallback, useEffect, useState } from 'react'
import { api, NetworkError } from './api.ts'
import { Home } from './pages/Home.tsx'
import { SignIn } from './pages/SignIn.tsx'
import { pwa, readCachedSignedIn, writeCachedSignedIn, type PwaState } from './pwa.ts'
import { StatusBanners } from './ui/PwaBar.tsx'

const loadSetup = () => import('./pages/Setup.tsx')
const loadDevicePage = () => import('./pages/DevicePage.tsx')
const loadDemo = () => import('./setup/demo.ts')

const Setup = lazy(() => loadSetup().then(m => ({ default: m.Setup })))
const DevicePage = lazy(() => loadDevicePage().then(m => ({ default: m.DevicePage })))

function hasStoredDemo(): boolean {
  try {
    return Boolean(sessionStorage.getItem('slate.demo.token')) && sessionStorage.getItem('slate.demo.origin') === location.origin
  } catch {
    return false
  }
}

type Route = { page: 'home' } | { page: 'setup' } | { page: 'device'; id: string } | { page: 'wifi'; id: string }

function route(hash: string): Route {
  const parts = hash.replace(/^#\/?/, '').split('/')
  if (parts[0] === 'setup') return { page: 'setup' }
  if (parts[0] === 'device' && parts[1]) return parts[2] === 'wifi' ? { page: 'wifi', id: parts[1] } : { page: 'device', id: parts[1] }
  return { page: 'home' }
}

const titles: Record<Route['page'], string> = {
  home: 'Slate',
  setup: 'Set up Slate',
  device: 'Slate',
  wifi: 'Change Wi-Fi',
}

export default function App() {
  const [signedIn, setSignedIn] = useState<boolean>()
  const [error, setError] = useState('')
  const [where, setWhere] = useState(() => route(location.hash))
  const [pwaState, setPwaState] = useState<PwaState>(pwa.state)

  useEffect(() => {
    pwa.start()
    return pwa.subscribe(setPwaState)
  }, [])

  useEffect(() => {
    document.title = titles[where.page]
  }, [where.page])

  useEffect(() => {
    const signedOut = () => {
      writeCachedSignedIn(false)
      setSignedIn(false)
    }
    window.addEventListener('slate-signed-out', signedOut)
    return () => window.removeEventListener('slate-signed-out', signedOut)
  }, [])

  useEffect(() => {
    const changed = () => setWhere(route(location.hash))
    window.addEventListener('hashchange', changed)
    return () => window.removeEventListener('hashchange', changed)
  }, [])

  const checkSession = useCallback(async () => {
    const invite = new URLSearchParams(location.hash.replace(/^#/, '')).get('invite')
    if (invite) {
      try {
        await api.signIn(invite)
        history.replaceState(null, '', `${location.pathname}${location.search}#/`)
        setWhere({ page: 'home' })
        setError('')
      } catch (failure) {
        if (failure instanceof NetworkError) {
          setError('No internet connection. Your setup link is still ready; tap Retry once back online.')
          setSignedIn(readCachedSignedIn())
          return
        }
        history.replaceState(null, '', `${location.pathname}${location.search}#/`)
        setWhere({ page: 'home' })
        setError(`That setup link didn’t work: ${(failure as Error).message}`)
      }
    }
    try {
      const owner = (await api.owner()).signed_in
      writeCachedSignedIn(owner)
      setSignedIn(owner)
      if (owner && !invite) setError('')
      if (owner && hasStoredDemo()) void loadDemo().then(({ demoSlate }) => demoSlate.goOnline())
    } catch (failure) {
      if (failure instanceof NetworkError && readCachedSignedIn()) {
        setSignedIn(true)
        return
      }
      setError(`Can’t reach your Slate service: ${(failure as Error).message}`)
      setSignedIn(false)
    }
  }, [])

  useEffect(() => {
    const run = () => { void checkSession() }
    run()
    const invited = () => { if (location.hash.includes('invite=')) run() }
    const online = () => run()
    window.addEventListener('hashchange', invited)
    window.addEventListener('online', online)
    return () => {
      window.removeEventListener('hashchange', invited)
      window.removeEventListener('online', online)
    }
  }, [checkSession])

  useEffect(() => {
    if (!signedIn) return
    const prefetch = () => {
      void loadSetup()
      void loadDevicePage()
    }
    if ('requestIdleCallback' in window) {
      const id = window.requestIdleCallback(prefetch, { timeout: 2000 })
      return () => window.cancelIdleCallback(id)
    }
    const id = setTimeout(prefetch, 300)
    return () => clearTimeout(id)
  }, [signedIn])

  const offline = !pwaState.online || !pwaState.reachable

  return (
    <main>
      <header className="bar mono">
        <a href="#/">Slate</a>
        {signedIn && where.page !== 'home' && <nav><a href="#/">Your Slates</a></nav>}
      </header>
      <div className="column">
        <StatusBanners state={pwaState} onRetry={() => void checkSession()} />
        {signedIn === false && <SignIn error={error} offline={offline} onSignedIn={() => void checkSession()} />}
        {signedIn && where.page === 'home' && <Home offline={offline} pwaState={pwaState} />}
        <Suspense fallback={null}>
          {signedIn && where.page === 'setup' && <Setup key="setup" offline={offline} />}
          {signedIn && where.page === 'wifi' && <Setup key={`wifi-${where.id}`} deviceId={where.id} offline={offline} />}
          {signedIn && where.page === 'device' && <DevicePage id={where.id} offline={offline} />}
        </Suspense>
      </div>
    </main>
  )
}
