import type { Device } from './api.ts'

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

export function readCachedSignedIn(): boolean {
  try {
    return localStorage.getItem(SIGNED_IN_KEY) === '1'
  } catch {
    return false
  }
}

export function writeCachedSignedIn(signedIn: boolean): void {
  try {
    if (signedIn) localStorage.setItem(SIGNED_IN_KEY, '1')
    else {
      localStorage.removeItem(SIGNED_IN_KEY)
      localStorage.removeItem(DEVICES_KEY)
    }
  } catch {
    return
  }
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
    if (!this.waitingWorker) {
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
      void this.registerServiceWorker()
    }
  }

  private async registerServiceWorker(): Promise<void> {
    try {
      const registration = await navigator.serviceWorker.register('/sw.js', { updateViaCache: 'none' })
      const watch = (worker: ServiceWorker | null) => {
        if (!worker) return
        if (worker.state === 'installed' && navigator.serviceWorker.controller) {
          this.waitingWorker = worker
          this.update({ updateReady: true })
          return
        }
        worker.addEventListener('statechange', () => {
          if (worker.state === 'installed' && navigator.serviceWorker.controller) {
            this.waitingWorker = worker
            this.update({ updateReady: true })
          }
        })
      }
      watch(registration.waiting)
      registration.addEventListener('updatefound', () => watch(registration.installing))
      navigator.serviceWorker.addEventListener('controllerchange', () => {
        if (this.reloading) return
        this.reloading = true
        location.reload()
      })
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') void registration.update().catch(() => {})
      })
      setInterval(() => { void registration.update().catch(() => {}) }, 60 * 60 * 1000)
    } catch (error) {
      console.warn('slate.pwa: service worker registration failed', error)
    }
  }
}

export const pwa = new PwaController()
