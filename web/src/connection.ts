import { ApiError, NetworkError, ServiceUnreachable } from './api.ts'

export type Probe =
  | { kind: 'boot'; signedIn: boolean }
  | { kind: 'offline' }
  | { kind: 'unreachable' }
  | { kind: 'invite_rejected'; message: string }
  | { kind: 'failed'; message: string }

export type Session = {
  signedIn: boolean | undefined
  invitePending: boolean
  error: string
}

export type Outcome = Session & {
  reached: boolean
  remember: boolean | null
}

export function probeOf(failure: unknown, duringInvite = false): Probe {
  if (failure instanceof ServiceUnreachable) return { kind: 'unreachable' }
  if (failure instanceof NetworkError) return { kind: 'offline' }
  if (failure instanceof ApiError && failure.status === 401) return { kind: 'boot', signedIn: false }
  const message = (failure as Error)?.message || String(failure)
  return duringInvite ? { kind: 'invite_rejected', message } : { kind: 'failed', message }
}

export function decideSession(cached: boolean | undefined, probe: Probe, invite: boolean): Outcome {
  switch (probe.kind) {
    case 'boot':
      return { signedIn: probe.signedIn, invitePending: false, error: '', reached: true, remember: probe.signedIn }
    case 'offline':
    case 'unreachable':
      return { signedIn: cached, invitePending: invite, error: '', reached: false, remember: null }
    case 'invite_rejected':
      return { signedIn: cached, invitePending: false, error: `That setup link didn’t work: ${probe.message}`, reached: true, remember: null }
    case 'failed':
      return { signedIn: cached, invitePending: false, error: `Something went wrong loading Slate: ${probe.message}`, reached: true, remember: null }
  }
}

export type Screen = 'blank' | 'signed_in' | 'sign_in' | 'sign_in_offline' | 'invite_waiting'

export function screenFor(session: Session, ready: boolean, offline: boolean): Screen {
  if (session.signedIn === true) return 'signed_in'
  if (session.signedIn === undefined && !ready) return 'blank'
  if (session.invitePending) return 'invite_waiting'
  return offline ? 'sign_in_offline' : 'sign_in'
}

export type LinkState = { online: boolean; reachable: boolean }

export type Banner = { word: string; text: string }

export function bannerFor(link: LinkState, hint: string): Banner | null {
  const extra = hint ? ` ${hint}` : ''
  if (!link.online) return { word: 'Offline', text: `No internet connection.${extra}` }
  if (!link.reachable) return { word: 'Reconnecting', text: `Can’t reach your Slate service right now. Trying again on its own.${extra}` }
  return null
}

export const RETRY_FIRST_MS = 2_000
export const RETRY_LONGEST_MS = 30_000

export function retryDelay(attempt: number, random: () => number = Math.random): number {
  const base = Math.min(RETRY_LONGEST_MS, RETRY_FIRST_MS * 2 ** Math.max(0, Math.min(attempt, 16)))
  const spread = 0.8 + 0.4 * Math.min(1, Math.max(0, random()))
  return Math.round(Math.min(RETRY_LONGEST_MS, base * spread))
}

export type Clock = {
  set: (run: () => void, ms: number) => unknown
  clear: (handle: unknown) => void
}

const realClock: Clock = {
  set: (run, ms) => setTimeout(run, ms),
  clear: handle => clearTimeout(handle as ReturnType<typeof setTimeout>),
}

export class Reconnector {
  private attempt = 0
  private timer: unknown = null
  private running = false
  private again = false
  private stopped = false
  waiting = false

  private readonly check: () => Promise<boolean>
  private readonly isOnline: () => boolean
  private readonly clock: Clock
  private readonly random: () => number

  constructor(check: () => Promise<boolean>, isOnline: () => boolean, clock: Clock = realClock, random: () => number = Math.random) {
    this.check = check
    this.isOnline = isOnline
    this.clock = clock
    this.random = random
  }

  kick(): void {
    if (this.stopped) return
    this.attempt = 0
    this.cancelTimer()
    void this.run()
  }

  wake(): void {
    if (this.waiting) this.kick()
  }

  noticeTrouble(): void {
    if (this.stopped || this.waiting || this.running || this.timer !== null) return
    this.kick()
  }

  stop(): void {
    this.stopped = true
    this.cancelTimer()
  }

  private cancelTimer(): void {
    if (this.timer !== null) this.clock.clear(this.timer)
    this.timer = null
  }

  private async run(): Promise<void> {
    if (this.running) {
      this.again = true
      return
    }
    this.running = true
    let reached = false
    try {
      reached = await this.check()
    } catch (failure) {
      console.warn('slate.connection: session check threw', failure)
      reached = false
    }
    this.running = false
    if (this.stopped) return
    if (this.again) {
      this.again = false
      void this.run()
      return
    }
    this.waiting = !reached
    if (reached) {
      this.attempt = 0
      return
    }
    if (!this.isOnline()) return
    const delay = retryDelay(this.attempt, this.random)
    this.attempt += 1
    this.timer = this.clock.set(() => {
      this.timer = null
      void this.run()
    }, delay)
  }
}

type HintListener = (hint: string) => void
const hintListeners = new Set<HintListener>()
const hintStack: { id: number; text: string }[] = []
let nextHintId = 0

function emitHint(): void {
  const text = hintStack.length ? hintStack[hintStack.length - 1].text : ''
  for (const listener of hintListeners) listener(text)
}

export function pushHint(text: string): () => void {
  const id = ++nextHintId
  hintStack.push({ id, text })
  emitHint()
  return () => {
    const at = hintStack.findIndex(item => item.id === id)
    if (at >= 0) hintStack.splice(at, 1)
    emitHint()
  }
}

export function currentHint(): string {
  return hintStack.length ? hintStack[hintStack.length - 1].text : ''
}

export function subscribeHint(listener: HintListener): () => void {
  hintListeners.add(listener)
  return () => {
    hintListeners.delete(listener)
  }
}
