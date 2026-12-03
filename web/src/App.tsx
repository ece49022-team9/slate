import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react'
import { bootstrap, bootstrapFrom, NetworkError, signIn, signOut, type Bootstrap, type Device } from './api.ts'
import { decideSession, probeOf, Reconnector, screenFor, type Outcome } from './connection.ts'
import { Home } from './pages/Home.tsx'
import {
  pwa,
  readCachedAuthState,
  takeEarlyBootstrap,
  writeCachedDevices,
  writeCachedOrigin,
  writeCachedSignedIn,
  type PwaState,
} from './pwa.ts'
import { StatusBanners } from './ui/PwaBar.tsx'

const loadDemo = () => import('./setup/demo.ts')
const Setup = lazy(() => import('./pages/Setup.tsx').then(m => ({ default: m.Setup })))
const DevicePage = lazy(() => import('./pages/DevicePage.tsx').then(m => ({ default: m.DevicePage })))
const Memory = lazy(() => import('./pages/Memory.tsx').then(m => ({ default: m.Memory })))
const Vault = lazy(() => import('./pages/Vault.tsx').then(m => ({ default: m.Vault })))
const Account = lazy(() => import('./pages/Account.tsx').then(m => ({ default: m.Account })))
const SignIn = lazy(() => import('./pages/SignIn.tsx').then(m => ({ default: m.SignIn })))
const BrowserLive = lazy(() => import('./browser/BrowserLive.tsx').then(m => ({ default: m.BrowserLive })))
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
  | { page: 'memory' }
  | { page: 'vault' }
  | { page: 'browser' }
  | { page: 'account' }
  | { page: 'device'; id: string }
  | { page: 'wifi'; id: string }
  | { page: 'dev'; tool: 'hub' | 'bench' }

function routeFromLocation(): Route {
  const s = location.hash.replace(/^#\/?/, '').split('?')[0] || (location.pathname.replace(/^\/+/, '').startsWith('dev') ? location.pathname.replace(/^\/+/, '') : '')
  const [a, b, c] = s.split('/').filter(Boolean)
  if (a === 'dev') return { page: 'dev', tool: b === 'bench' ? 'bench' : 'hub' }
  if (a === 'setup' || a === 'memory' || a === 'vault' || a === 'browser' || a === 'account') return { page: a }
  if (a === 'device' && b) return c === 'wifi' ? { page: 'wifi', id: b } : { page: 'device', id: b }
  return { page: 'home' }
}

const titles: Record<Route['page'], string> = {
  home: 'Slate',
  setup: 'Set up Slate',
  memory: 'Memory',
  vault: 'Vault',
  browser: 'Live browser',
  account: 'Account',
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

function inviteFromHash(): string {
  return new URLSearchParams(location.hash.replace(/^#/, '')).get('invite') ?? ''
}

export default function App() {
  const [signedIn, setSignedIn] = useState<boolean | undefined>(() =>
    location.hash.includes('invite=') ? undefined : readCachedAuthState(),
  )
  const [invitePending, setInvitePending] = useState(false)
  const [bootDevices, setBootDevices] = useState<Device[] | undefined>(undefined)
  const [bootReady, setBootReady] = useState(false)
  const [signingOut, setSigningOut] = useState(false)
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
      if (!inviteFromHash()) sessionGen.current += 1
      writeCachedSignedIn(false)
      setSignedIn(false)
      setInvitePending(false)
      setBootDevices(undefined)
      setBootReady(true)
    }
    window.addEventListener('slate-signed-out', signedOut)
    return () => window.removeEventListener('slate-signed-out', signedOut)
  }, [])

  const isDev = where.page === 'dev'

  useEffect(() => {
    const changed = () => { setWhere(routeFromLocation()); setBootDevices(undefined) }
    window.addEventListener('hashchange', changed)
    window.addEventListener('popstate', changed)
    return () => {
      window.removeEventListener('hashchange', changed)
      window.removeEventListener('popstate', changed)
    }
  }, [])

  const settle = useCallback((outcome: Outcome) => {
    if (outcome.remember !== null) writeCachedSignedIn(outcome.remember)
    setSignedIn(outcome.signedIn)
    setInvitePending(outcome.invitePending)
    setError(outcome.error)
    setBootReady(true)
    if (outcome.signedIn === false) setBootDevices(undefined)
  }, [])

  const checkSession = useCallback(async (): Promise<boolean> => {
    const gen = ++sessionGen.current
    const invite = inviteFromHash()
    if (invite) {
      takeEarlyBootstrap()
      try {
        await signIn(invite)
        if (gen !== sessionGen.current) return true
        history.replaceState(null, '', `${location.pathname}${location.search}#/`)
        setWhere({ page: 'home' })
      } catch (failure) {
        if (gen !== sessionGen.current) return true
        const outcome = decideSession(readCachedAuthState(), probeOf(failure, true), true)
        if (outcome.reached) {
          history.replaceState(null, '', `${location.pathname}${location.search}#/`)
          setWhere({ page: 'home' })
        }
        settle(outcome)
        return outcome.reached
      }
    }
    let boot: Bootstrap
    try {
      const early = invite ? null : takeEarlyBootstrap()
      boot = early ? await bootstrapFrom(early) : await bootstrap()
    } catch (failure) {
      if (gen !== sessionGen.current) return true
      const outcome = decideSession(readCachedAuthState(), probeOf(failure), false)
      settle(outcome)
      return outcome.reached
    }
    if (gen !== sessionGen.current) return true
    applyBootstrap(boot)
    if (boot.devices) setBootDevices(boot.devices)
    settle(decideSession(readCachedAuthState(), { kind: 'boot', signedIn: boot.signed_in }, false))
    if (boot.signed_in && hasStoredDemo()) void loadDemo().then(({ demoSlate }) => demoSlate.goOnline())
    return true
  }, [settle])

  const reconnector = useRef<Reconnector | null>(null)

  useEffect(() => {
    if (isDev) return
    const loop = new Reconnector(checkSession, () => navigator.onLine !== false)
    reconnector.current = loop
    loop.kick()
    const invited = () => { if (location.hash.includes('invite=')) loop.kick() }
    const online = () => loop.kick()
    const visible = () => { if (document.visibilityState === 'visible') loop.wake() }
    const network = (event: Event) => { if (!(event as CustomEvent<boolean>).detail) loop.noticeTrouble() }
    window.addEventListener('slate-network', network)
    window.addEventListener('hashchange', invited)
    window.addEventListener('online', online)
    document.addEventListener('visibilitychange', visible)
    return () => {
      loop.stop()
      reconnector.current = null
      window.removeEventListener('slate-network', network)
      window.removeEventListener('hashchange', invited)
      window.removeEventListener('online', online)
      document.removeEventListener('visibilitychange', visible)
    }
  }, [checkSession, isDev])

  const handleSignOut = useCallback(async () => {
    setSigningOut(true)
    setError('')
    try {
      await signOut()
      sessionGen.current += 1
      writeCachedSignedIn(false)
      setSignedIn(false)
      setInvitePending(false)
      setBootDevices(undefined)
      setBootReady(true)
      history.replaceState(null, '', `${location.pathname}${location.search}#/`)
      setWhere({ page: 'home' })
    } catch (failure) {
      setError(
        failure instanceof NetworkError
          ? 'Could not sign out because the connection dropped.'
          : (failure as Error).message,
      )
    } finally {
      setSigningOut(false)
    }
  }, [])

  const offline = !pwaState.online || !pwaState.reachable
  const screen = screenFor({ signedIn, invitePending, error }, bootReady, offline)
  const signedInView = screen === 'signed_in'
  const fallback = screen === 'sign_in_offline'
    ? 'Sign in once you reconnect.'
    : signedInView ? 'Live status and changes return once you reconnect.' : ''
  const retry = () => reconnector.current?.kick()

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
          signedInView && (
            <nav style={{ flexWrap: 'wrap', justifyContent: 'flex-end' }}>
              <a href="#/" aria-current={where.page === 'home' ? 'page' : undefined}>Slates</a>
              <a href="#/memory" aria-current={where.page === 'memory' ? 'page' : undefined}>Memory</a>
              <a href="#/vault" aria-current={where.page === 'vault' ? 'page' : undefined}>Vault</a>
              <a href="#/account" aria-current={where.page === 'account' ? 'page' : undefined}>Account</a>
              <button
                type="button"
                className="text"
                style={{ textDecoration: 'none', padding: 0, textTransform: 'inherit', letterSpacing: 'inherit' }}
                disabled={offline || signingOut}
                onClick={() => void handleSignOut()}
              >
                {signingOut ? 'Signing out...' : 'Sign out'}
              </button>
            </nav>
          )
        )}
      </header>
      {isDev ? (
        <>
          {(!pwaState.online || pwaState.updateReady) && (
            <div className="column">
              <StatusBanners state={{ ...pwaState, reachable: true }} fallback="Boards on USB and the simulator bridge still work. Cloud checks wait until you reconnect." />
            </div>
          )}
          <Suspense fallback={null}>{where.tool === 'bench' ? <Bench /> : <DevHub />}</Suspense>
        </>
      ) : (
      <div className={where.page === 'browser' ? 'column wide' : 'column'}>
        <StatusBanners state={pwaState} fallback={fallback} onRetry={retry} />
        {signedInView && error && <p className="error" role="alert">{error}</p>}
        {signedInView && where.page === 'home' && <Home offline={offline} pwaState={pwaState} initialDevices={bootDevices} bootReady={bootReady} />}
        <Suspense fallback={null}>
          {(screen === 'sign_in' || screen === 'sign_in_offline' || screen === 'invite_waiting') && (
            <SignIn error={error} offline={offline} waiting={screen === 'invite_waiting'} onSignedIn={() => retry()} />
          )}
          {signedInView && where.page === 'setup' && <Setup key="setup" offline={offline} />}
          {signedInView && where.page === 'memory' && <Memory offline={offline} />}
          {signedInView && where.page === 'vault' && <Vault offline={offline} />}
          {signedInView && where.page === 'browser' && <BrowserLive offline={offline} />}
          {signedInView && where.page === 'account' && <Account offline={offline} onSignOut={handleSignOut} />}
          {signedInView && where.page === 'wifi' && <Setup key={`wifi-${where.id}`} deviceId={where.id} offline={offline} />}
          {signedInView && where.page === 'device' && <DevicePage id={where.id} offline={offline} />}
        </Suspense>
      </div>
      )}
    </main>
  )
}
