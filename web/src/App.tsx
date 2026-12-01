import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, api, NetworkError, type Bootstrap, type Device } from './api.ts'
import { Home } from './pages/Home.tsx'
import { SignIn } from './pages/SignIn.tsx'
import {
  pwa,
  readCachedAuthState,
  readCachedSignedIn,
  takeEarlyBootstrap,
  writeCachedDevices,
  writeCachedOrigin,
  writeCachedSignedIn,
  type PwaState,
} from './pwa.ts'
import { StatusBanners } from './ui/PwaBar.tsx'

const loadSetup = () => import('./pages/Setup.tsx')
const loadDevicePage = () => import('./pages/DevicePage.tsx')
const loadDemo = () => import('./setup/demo.ts')

const Setup = lazy(() => loadSetup().then(m => ({ default: m.Setup })))
const DevicePage = lazy(() => loadDevicePage().then(m => ({ default: m.DevicePage })))
const Bench = lazy(() => import('./pages/Bench.tsx').then(m => ({ default: m.Bench })))
const DevHub = lazy(() => import('./pages/DevHub.tsx').then(m => ({ default: m.DevHub })))

function hasStoredDemo(): boolean {
  try {
    return Boolean(sessionStorage.getItem('slate.demo.token')) && sessionStorage.getItem('slate.demo.origin') === location.origin
  } catch {
    return false
  }
}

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
  if (parts[0] === 'dev') return { page: 'dev', tool: parts[1] === 'bench' ? 'bench' : 'hub' }
  if (parts[0] === 'setup') return { page: 'setup' }
  if (parts[0] === 'device' && parts[1]) return parts[2] === 'wifi' ? { page: 'wifi', id: parts[1] } : { page: 'device', id: parts[1] }
  return { page: 'home' }
}

const titles: Record<Route['page'], string> = {
  home: 'Slate',
  setup: 'Set up Slate',
  device: 'Slate',
  wifi: 'Change Wi-Fi',
  dev: 'Slate Dev',
}

function applyBootstrap(boot: Bootstrap): void {
  writeCachedSignedIn(boot.signed_in)
  if (boot.signed_in) {
    if (boot.origin) writeCachedOrigin(boot.origin)
    if (Array.isArray(boot.devices)) writeCachedDevices(boot.devices)
  }
}

export default function App() {
  const [signedIn, setSignedIn] = useState<boolean | undefined>(() =>
    location.hash.includes('invite=') ? undefined : readCachedAuthState(),
  )
  const [bootDevices, setBootDevices] = useState<Device[] | undefined>(undefined)
  const [bootReady, setBootReady] = useState(false)
  const [error, setError] = useState('')
  const [where, setWhere] = useState(() => routeFromLocation())
  const [pwaState, setPwaState] = useState<PwaState>(pwa.state)
  const sessionGen = useRef(0)

  useEffect(() => {
    pwa.start()
    return pwa.subscribe(setPwaState)
  }, [])

  useEffect(() => {
    document.title = titles[where.page]
  }, [where.page])

  useEffect(() => {
    const signedOut = () => {
      sessionGen.current += 1
      writeCachedSignedIn(false)
      setSignedIn(false)
      setBootDevices(undefined)
      setBootReady(true)
    }
    window.addEventListener('slate-signed-out', signedOut)
    return () => window.removeEventListener('slate-signed-out', signedOut)
  }, [])

  const isDev = where.page === 'dev'

  useEffect(() => {
    const changed = () => setWhere(routeFromLocation())
    window.addEventListener('hashchange', changed)
    window.addEventListener('popstate', changed)
    return () => {
      window.removeEventListener('hashchange', changed)
      window.removeEventListener('popstate', changed)
    }
  }, [])

  const checkSession = useCallback(async () => {
    const gen = ++sessionGen.current
    const invite = new URLSearchParams(location.hash.replace(/^#/, '')).get('invite')
    if (invite) {
      takeEarlyBootstrap()
      try {
        await api.signIn(invite)
        if (gen !== sessionGen.current) return
        history.replaceState(null, '', `${location.pathname}${location.search}#/`)
        setWhere({ page: 'home' })
        setError('')
      } catch (failure) {
        if (gen !== sessionGen.current) return
        if (failure instanceof NetworkError) {
          setError('No internet connection. Your setup link is still ready; tap Retry once back online.')
          setSignedIn(readCachedSignedIn())
          setBootReady(true)
          return
        }
        history.replaceState(null, '', `${location.pathname}${location.search}#/`)
        setWhere({ page: 'home' })
        setError(`That setup link didn’t work: ${(failure as Error).message}`)
      }
    }
    try {
      const early = !invite ? takeEarlyBootstrap() : null
      let boot: Bootstrap
      if (early) {
        const result = await early
        if (gen !== sessionGen.current) return
        if (!result.ok) {
          if ('network' in result) {
            pwa.setReachable(false)
            throw new NetworkError(result.message)
          }
          pwa.setReachable(true)
          throw new ApiError(result.status, result.message)
        }
        pwa.setReachable(true)
        boot = result.data
      } else {
        boot = await api.bootstrap()
        if (gen !== sessionGen.current) return
      }
      applyBootstrap(boot)
      if (boot.devices) setBootDevices(boot.devices)
      setSignedIn(boot.signed_in)
      setBootReady(true)
      if (boot.signed_in && !invite) setError('')
      if (boot.signed_in && hasStoredDemo()) void loadDemo().then(({ demoSlate }) => demoSlate.goOnline())
    } catch (failure) {
      if (gen !== sessionGen.current) return
      setBootReady(true)
      if (failure instanceof NetworkError && readCachedSignedIn()) {
        setSignedIn(true)
        return
      }
      setError(`Can’t reach your Slate service: ${(failure as Error).message}`)
      setSignedIn(false)
    }
  }, [])

  useEffect(() => {
    if (isDev) return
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
  }, [checkSession, isDev])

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
        <>
          <StatusBanners state={pwaState} hideOffline onRetry={() => void checkSession()} />
          <Suspense fallback={null}>{where.tool === 'bench' ? <Bench /> : <DevHub />}</Suspense>
        </>
      ) : (
      <div className="column">
        <StatusBanners state={pwaState} onRetry={() => void checkSession()} />
        {signedIn === false && <SignIn error={error} offline={offline} onSignedIn={() => void checkSession()} />}
        {signedIn && where.page === 'home' && <Home offline={offline} pwaState={pwaState} initialDevices={bootDevices} bootReady={bootReady} />}
        <Suspense fallback={null}>
          {signedIn && where.page === 'setup' && <Setup key="setup" offline={offline} />}
          {signedIn && where.page === 'wifi' && <Setup key={`wifi-${where.id}`} deviceId={where.id} offline={offline} />}
          {signedIn && where.page === 'device' && <DevicePage id={where.id} offline={offline} />}
        </Suspense>
      </div>
      )}
    </main>
  )
}
