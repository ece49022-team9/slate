import type { Bootstrap, Device } from './api.ts'

export interface BeforeInstallPromptEvent extends Event {
  prompt(): Promise<void>
  readonly userChoice: Promise<{ outcome: 'accepted' | 'dismissed' }>
}

export type PwaState = {
  online: boolean
  reachable: boolean
  updateReady: boolean
  canInstall: boolean
  iosInstallHint: boolean
  standalone: boolean
  installDismissed: boolean
}

const SIGNED_IN_KEY = 'slate.owner.signedIn'
const DEVICES_KEY = 'slate.cache.devices'
const ORIGIN_KEY = 'slate.cache.origin'
const INSTALL_DISMISSED_KEY = 'slate.pwa.installDismissed'

export function isStandalone(): boolean {
  if (typeof window === 'undefined') return false
  const nav = navigator as Navigator & { standalone?: boolean }
  return Boolean(nav.standalone) || window.matchMedia('(display-mode: standalone)').matches
}

export function isIosDevice(): boolean {
  if (typeof navigator === 'undefined') return false
  return /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
}

export function readCachedAuthState(): boolean | undefined {
  try {
    const raw = localStorage.getItem(SIGNED_IN_KEY)
    if (raw === '1') return true
    if (raw === '0') return false
    return undefined
  } catch {
    return undefined
  }
}

export function readCachedSignedIn(): boolean {
  return readCachedAuthState() === true
}

export function writeCachedSignedIn(signedIn: boolean): void {
  try {
    localStorage.setItem(SIGNED_IN_KEY, signedIn ? '1' : '0')
    if (!signedIn) {
      localStorage.removeItem(DEVICES_KEY)
      localStorage.removeItem(ORIGIN_KEY)
    }
  } catch {
    return
  }
}

export function readCachedOrigin(): string {
  try {
    return localStorage.getItem(ORIGIN_KEY) ?? ''
  } catch {
    return ''
  }
}

export function writeCachedOrigin(origin: string): void {
  try {
    if (origin) localStorage.setItem(ORIGIN_KEY, origin)
  } catch {
    return
  }
}

export type EarlyBootstrap =
  | { ok: true; data: Bootstrap }
  | { ok: false; network: true; message: string }
  | { ok: false; status: number; message: string }

export function takeEarlyBootstrap(): Promise<EarlyBootstrap> | null {
  if (typeof window === 'undefined') return null
  const win = window as Window & { __sb?: Promise<EarlyBootstrap> }
  const pending = win.__sb ?? null
  delete win.__sb
  return pending
}

export function readCachedDevices(): { devices: Device[]; savedAt: number } | null {
  try {
    const raw = localStorage.getItem(DEVICES_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as { devices?: Device[]; savedAt?: number }
    if (!Array.isArray(parsed.devices) || typeof parsed.savedAt !== 'number') return null
    return { devices: parsed.devices, savedAt: parsed.savedAt }
  } catch {
    return null
  }
}

export function writeCachedDevices(devices: Device[]): void {
  try {
    localStorage.setItem(DEVICES_KEY, JSON.stringify({ devices, savedAt: Date.now() }))
  } catch {
    return
  }
}

export function extractInvite(input: string): string {
  const trimmed = input.trim()
  if (!trimmed) return ''
  try {
    const url = new URL(trimmed)
    const fromHash = new URLSearchParams(url.hash.replace(/^#/, '')).get('invite')
    if (fromHash) return fromHash.trim()
    const fromQuery = url.searchParams.get('invite')
    if (fromQuery) return fromQuery.trim()
  } catch {
    const match = trimmed.match(/(?:^|[#?&])invite=([^&#\s]+)/)
    if (match) return decodeURIComponent(match[1]).trim()
  }
  return trimmed
}

type Listener = (state: PwaState) => void

class PwaController {
  private listeners = new Set<Listener>()
  private deferredInstall: BeforeInstallPromptEvent | null = null
  private waitingWorker: ServiceWorker | null = null
  private started = false
  private reloading = false
  state: PwaState = {
    online: typeof navigator === 'undefined' ? true : navigator.onLine,
    reachable: true,
    updateReady: false,
    canInstall: false,
    iosInstallHint: false,
    standalone: false,
    installDismissed: false,
  }

  private emit(): void {
    const snapshot = { ...this.state }
    for (const listener of this.listeners) listener(snapshot)
  }

  private update(patch: Partial<PwaState>): void {
    let changed = false
    for (const key of Object.keys(patch) as (keyof PwaState)[]) {
      if (this.state[key] !== patch[key]) {
        changed = true
        break
      }
    }
    if (!changed) return
    this.state = { ...this.state, ...patch }
    this.emit()
  }

  subscribe(listener: Listener): () => void {
    this.listeners.add(listener)
    listener({ ...this.state })
    return () => this.listeners.delete(listener)
  }

  setReachable(reachable: boolean): void {
    this.update({ reachable, online: typeof navigator === 'undefined' ? reachable : navigator.onLine })
  }

  dismissInstall(): void {
    try {
      localStorage.setItem(INSTALL_DISMISSED_KEY, '1')
    } catch {
      return
    }
    this.update({ installDismissed: true })
  }

  async promptInstall(): Promise<boolean> {
    const prompt = this.deferredInstall
    if (!prompt) return false
    this.deferredInstall = null
    this.update({ canInstall: false })
    await prompt.prompt()
    const choice = await prompt.userChoice
    return choice.outcome === 'accepted'
  }

  applyUpdate(): void {
    if (!this.waitingWorker || this.waitingWorker.state !== 'installed') {
      location.reload()
      return
    }
    this.waitingWorker.postMessage({ type: 'SKIP_WAITING' })
  }

  start(): void {
    if (this.started || typeof window === 'undefined') return
    this.started = true
    const standalone = isStandalone()
    let dismissed = false
    try {
      dismissed = localStorage.getItem(INSTALL_DISMISSED_KEY) === '1'
    } catch {
      dismissed = false
    }
    this.update({
      online: navigator.onLine,
      standalone,
      installDismissed: dismissed,
      iosInstallHint: isIosDevice() && !standalone,
    })

    window.addEventListener('online', () => this.update({ online: true }))
    window.addEventListener('offline', () => this.update({ online: false, reachable: false }))
    window.addEventListener('slate-network', event => {
      const ok = Boolean((event as CustomEvent<boolean>).detail)
      this.setReachable(ok)
    })
    window.addEventListener('beforeinstallprompt', event => {
      event.preventDefault()
      this.deferredInstall = event as BeforeInstallPromptEvent
      this.update({ canInstall: !isStandalone() })
    })
    window.addEventListener('appinstalled', () => {
      this.deferredInstall = null
      this.update({ canInstall: false, standalone: true, iosInstallHint: false })
    })

    const modeQuery = window.matchMedia('(display-mode: standalone)')
    modeQuery.addEventListener?.('change', event => {
      this.update({ standalone: event.matches, iosInstallHint: isIosDevice() && !event.matches })
    })

    if ('serviceWorker' in navigator && !import.meta.env.DEV) {
      const registerLater = () => { void this.registerServiceWorker() }
      if (document.readyState === 'complete') setTimeout(registerLater, 0)
      else window.addEventListener('load', () => setTimeout(registerLater, 0), { once: true })
    }
  }

  private async registerServiceWorker(): Promise<void> {
    try {
      let hadController = Boolean(navigator.serviceWorker.controller)
      const watched = new WeakSet<ServiceWorker>()
      const registration = await navigator.serviceWorker.register('/sw.js', { updateViaCache: 'none' })
      const watch = (worker: ServiceWorker | null) => {
        if (!worker || watched.has(worker)) return
        watched.add(worker)
        if (worker.state === 'installed' && navigator.serviceWorker.controller) {
          this.waitingWorker = worker
          this.update({ updateReady: true })
        }
        worker.addEventListener('statechange', () => {
          if (worker.state === 'installed' && navigator.serviceWorker.controller) {
            this.waitingWorker = worker
            this.update({ updateReady: true })
          } else if (this.waitingWorker === worker && worker.state !== 'installed') {
            this.waitingWorker = null
          }
        })
      }
      const inspect = () => {
        watch(registration.waiting)
        watch(registration.installing)
      }
      inspect()
      registration.addEventListener('updatefound', () => watch(registration.installing))
      navigator.serviceWorker.addEventListener('controllerchange', () => {
        if (!hadController) {
          hadController = true
          return
        }
        if (this.reloading) return
        this.reloading = true
        location.reload()
      })
      const checkUpdate = () => {
        void registration.update().then(inspect).catch(() => {})
      }
      if (hadController) checkUpdate()
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') checkUpdate()
      })
      setInterval(checkUpdate, 60 * 60 * 1000)
    } catch (error) {
      console.warn('slate.pwa: service worker registration failed', error)
    }
  }
}

export const pwa = new PwaController()
