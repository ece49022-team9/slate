import { useEffect, useState } from 'react'
import { call, NetworkError } from '../api.ts'
import { events } from '../events.ts'
import styles from './live.css?inline'

export type BrowserPage = { title: string; url: string }

export type BrowserAction = {
  id: number
  kind: string
  at: number
  still: boolean
  page?: string
  text?: string
  option?: string
  key?: string
  control?: { name?: string }
  box?: { x: number; y: number; width: number; height: number }
  point?: { x: number; y: number }
  [field: string]: unknown
}

export type BrowserError = { after: number; kind?: string; text?: string; [field: string]: unknown }

export type BrowserActivity = {
  online: boolean
  active: boolean
  held: boolean
  page: BrowserPage | null
}

export type BrowserLiveState = BrowserActivity & {
  version: number | null
  actions: BrowserAction[]
  errors: BrowserError[]
}

function addStyles(): void {
  if (typeof document === 'undefined' || document.getElementById('slate-live-css')) return
  const tag = document.createElement('style')
  tag.id = 'slate-live-css'
  tag.textContent = styles
  document.head.append(tag)
}

addStyles()

export const browserApi = {
  live: (version?: number | null, wait = 0) => {
    const query = new URLSearchParams()
    if (version !== undefined && version !== null) query.set('version', String(version))
    if (wait) query.set('wait', String(wait))
    const suffix = query.size ? `?${query}` : ''
    return call<BrowserLiveState>('GET', `/browser/live${suffix}`)
  },
}

export function socketUrl(path: string): string {
  return `${location.origin.replace(/^http/, 'ws')}/api/browser${path}`
}

export function useBrowserActivity(offline: boolean): BrowserActivity | null {
  const [activity, setActivity] = useState<BrowserActivity | null>(null)
  useEffect(() => {
    if (offline) return
    let live = true
    const load = () => browserApi.live()
      .then(state => {
        if (live) setActivity({ online: state.online, active: state.active, held: state.held, page: state.page })
      })
      .catch(failure => {
        if (!live || failure instanceof NetworkError) return
        console.warn('slate.browser: could not read the agent browser', failure)
      })
    load()
    const unsubscribe = events.subscribe(event => {
      if (event.type === 'browser') setActivity({ online: event.online, active: event.active, held: event.held, page: event.page })
      else if (event.type === 'reconnect') load()
    })
    const timer = setInterval(() => {
      if (!events.connected && document.visibilityState === 'visible') load()
    }, 15_000)
    return () => { live = false; unsubscribe(); clearInterval(timer) }
  }, [offline])
  return activity
}

function quoted(text: unknown): string {
  const value = String(text ?? '').replace(/\s+/g, ' ').trim()
  return `“${value.length > 48 ? `${value.slice(0, 45)}...` : value}”`
}

export function describeAction(action: BrowserAction): string {
  const name = action.control?.name
  if (action.kind === 'take over') return 'You took over the browser'
  if (action.kind === 'hand back') return 'You handed the browser back'
  if (action.kind === 'click') return name ? `Clicked ${name}` : 'Clicked'
  if (action.kind === 'type') {
    const typed = action.text ? `Typed ${quoted(action.text)}` : 'Typed'
    return name ? `${typed} into ${name}` : typed
  }
  if (action.kind === 'choose') {
    const chosen = action.option ? `Chose ${quoted(action.option)}` : 'Chose'
    return name ? `${chosen} in ${name}` : chosen
  }
  if (action.kind === 'key') return `Pressed ${action.key}`
  if (action.kind === 'open') return `Opened ${String(action.page ?? 'a page').replace(/^https?:\/\/(www\.)?/, '').replace(/\/$/, '')}`
  return 'Scrolled'
}

export function describeError(error: BrowserError): string {
  if (error.kind === 'response') return `${error.method} ${error.url} answered ${error.status}`
  if (error.kind === 'request') return `${error.method} ${error.url} failed: ${error.reason}`
  if (error.kind === 'crash') return 'The page crashed'
  return String(error.message ?? 'Something went wrong on the page')
}

export function clock(at: number): string {
  return new Date(at).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', second: '2-digit' })
}

export function WatchLive({ offline }: { offline: boolean }) {
  const activity = useBrowserActivity(offline)
  if (offline || !activity?.online || !(activity.active || activity.held)) return null
  const where = activity.page?.title || activity.page?.url || 'a webpage'
  return (
    <ul className="tiles watch-live">
      <li>
        <a className={`tile ${activity.held ? 'held' : ''}`} href="#/browser">
          <span aria-hidden="true" className={`dot ${activity.held ? 'bad' : 'working'}`} />
          <span className="grow">{activity.held ? 'You have the browser' : 'Watch live'}</span>
          <span className="meta">{activity.held ? 'Hand it back when done' : `Slate is on ${where}`}</span>
        </a>
      </li>
    </ul>
  )
}
