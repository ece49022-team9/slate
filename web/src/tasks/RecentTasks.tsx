import { useEffect, useState } from 'react'
import { NetworkError } from '../api.ts'
import { events } from '../events.ts'
import {
  relativeTime,
  statusDot,
  statusLabel,
  taskHistory,
  taskScreenUrl,
  type ActiveTask,
  type RecentTask,
} from './history.ts'

const STYLE = `.task-row-main { display: flex; align-items: center; justify-content: space-between; gap: 12px; width: 100%; } .task-row-copy { display: flex; flex-direction: column; gap: 0.3rem; min-width: 0; flex: 1; } .task-thumb { flex: none; padding: 3px; border-radius: 9px; background: #0b0d11; border: 1px solid var(--line); box-shadow: 0 2px 8px var(--shadow); } .task-thumb img { display: block; width: 39px; height: 52px; aspect-ratio: 3 / 4; image-rendering: pixelated; border-radius: 6px; } .task-screen { margin: 0.75rem 0 0.85rem; padding: 10px; width: fit-content; max-width: 100%; border-radius: 20px; background: #0b0d11; border: 1px solid var(--line); box-shadow: 0 4px 16px var(--shadow); } .task-screen img { display: block; width: 240px; max-width: 100%; height: auto; aspect-ratio: 3 / 4; image-rendering: pixelated; border-radius: 12px; }`

if (typeof document !== 'undefined' && !document.getElementById('slate-task-screen')) {
  const style = document.createElement('style')
  style.id = 'slate-task-screen'
  style.textContent = STYLE
  document.head.append(style)
}

export function RecentTasks({ offline }: { offline: boolean }) {
  const [tasks, setTasks] = useState<RecentTask[] | undefined>(undefined)
  const [active, setActive] = useState<ActiveTask[]>([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [expanded, setExpanded] = useState<string | null>(null)
  const [missingScreens, setMissingScreens] = useState<Record<string, boolean>>({})
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    let live = true
    const load = () => {
      if (offline) return
      setLoading(true)
      taskHistory.list()
        .then(found => {
          if (!live) return
          setTasks(found.tasks)
          setActive(found.active)
          setMissingScreens({})
          setError('')
        })
        .catch(failure => {
          if (!live) return
          if (failure instanceof NetworkError) return
          console.warn('slate.tasks: could not load recent tasks', failure)
          setError((failure as Error).message || 'Could not load recent tasks.')
        })
        .finally(() => {
          if (live) setLoading(false)
        })
    }
    load()
    const unsubscribe = events.subscribe(event => {
      if (event.type === 'tasks' || event.type === 'reconnect') load()
    })
    const timer = setInterval(() => {
      if (!events.connected && document.visibilityState === 'visible') load()
    }, 30_000)
    return () => { live = false; unsubscribe(); clearInterval(timer) }
  }, [offline, attempt])

  const toggle = (id: string) => setExpanded(current => (current === id ? null : id))
  const markScreenMissing = (id: string) => {
    setMissingScreens(current => (current[id] ? current : { ...current, [id]: true }))
  }

  return (
    <section aria-label="Recent tasks">
      <div className="task-head">
        <h2>Recent tasks</h2>
        <button
          type="button"
          className="text"
          disabled={offline || loading}
          onClick={() => setAttempt(count => count + 1)}
        >
          {loading ? 'Refreshing…' : 'Refresh'}
        </button>
      </div>
      {active.length > 0 && (
        <div className="mono status" role="status" style={{ marginBottom: '0.75rem' }}>
          <span aria-hidden="true" className="dot working" />
          {active.length} pending
        </div>
      )}
      {error && !tasks && (
        <div className="note bad" role="alert">
          <p>{error}</p>
          <div className="actions">
            <button
              type="button"
              className="pill"
              disabled={offline}
              onClick={() => setAttempt(count => count + 1)}
            >
              Try again
            </button>
          </div>
        </div>
      )}
      {!error && tasks === undefined && offline && (
        <div className="note">
          <p className="quiet">Recent tasks load once you reconnect.</p>
        </div>
      )}
      {tasks !== undefined && tasks.length === 0 && (
        <div className="note">
          <p className="quiet">No completed or failed tasks yet. Background and scheduled tasks show here once they finish.</p>
        </div>
      )}
      {tasks && tasks.length > 0 && (
        <ul className="tiles">
          {tasks.map(task => {
            const open = expanded === task.id
            const showScreen = Boolean(task.has_screen) && !missingScreens[task.id]
            const screenSrc = showScreen ? taskScreenUrl(task.id) : ''
            return (
              <li key={task.id} className="open">
                <button
                  type="button"
                  className="tile task-btn"
                  aria-expanded={open}
                  onClick={() => toggle(task.id)}
                >
                  <span className="task-row-main">
                    <span className="task-row-copy">
                      <span className="task-meta">
                        <span className="mono status">
                          <span aria-hidden="true" className={`dot ${statusDot(task.status)}`} />
                          {statusLabel(task.status)}
                        </span>
                        <span className="task-time">{relativeTime(task.ended_at)}</span>
                      </span>
                      <span className="task-title">{task.title}</span>
                      <span className="task-verify">{task.verification.result}</span>
                    </span>
                    {showScreen && !open && (
                      <span className="task-thumb" aria-hidden="true">
                        <img
                          src={screenSrc}
                          width={39}
                          height={52}
                          alt=""
                          loading="lazy"
                          decoding="async"
                          onError={() => markScreenMissing(task.id)}
                        />
                      </span>
                    )}
                  </span>
                </button>
                {open && (
                  <div className="body task-body">
                    {showScreen && (
                      <figure className="task-screen">
                        <img
                          src={screenSrc}
                          width={240}
                          height={320}
                          alt={`Slate screen for ${task.title}`}
                          loading="lazy"
                          decoding="async"
                          onError={() => markScreenMissing(task.id)}
                        />
                      </figure>
                    )}
                    {task.summary && <p className="task-detail">{task.summary}</p>}
                    {task.request && task.request !== task.title && (
                      <p className="hint">Request: {task.request}</p>
                    )}
                    {task.verification.evidence && (
                      <p className="hint mono">Evidence: {task.verification.evidence}</p>
                    )}
                  </div>
                )}
              </li>
            )
          })}
        </ul>
      )}
      {offline && tasks && tasks.length > 0 && (
        <p className="hint">Showing last loaded tasks. Updates return once you reconnect.</p>
      )}
      {error && tasks && <p className="error" role="alert">{error}</p>}
    </section>
  )
}
