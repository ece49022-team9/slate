import { useEffect, useState } from 'react'
import { NetworkError } from '../api.ts'
import { events } from '../events.ts'
import { answered, answerProblem, approvals, heading, type Choice, type Waiting } from './answers.ts'

export function Approvals({ offline }: { offline: boolean }) {
  const [waiting, setWaiting] = useState<Waiting[]>([])
  const [busy, setBusy] = useState('')
  const [note, setNote] = useState('')
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    let live = true
    const load = () => approvals.list()
      .then(found => { if (live) setWaiting(found.approvals) })
      .catch(failure => {
        if (!(failure instanceof NetworkError)) console.warn('slate.approvals: could not load pending approvals', failure)
      })
    load()
    const unsubscribe = events.subscribe(event => {
      if (event.type === 'approvals' || event.type === 'reconnect') load()
    })
    const timer = setInterval(() => {
      if (!events.connected && document.visibilityState === 'visible') load()
    }, 15_000)
    return () => { live = false; unsubscribe(); clearInterval(timer) }
  }, [offline, attempt])

  const answer = async (item: Waiting, choice: Choice) => {
    setBusy(`${item.request_id}:${choice}`)
    setNote('')
    try {
      await approvals.answer(item, choice)
      setWaiting(current => current.filter(each => each.request_id !== item.request_id))
      setNote(answered(choice))
    } catch (failure) {
      const problem = answerProblem(failure)
      console.warn('slate.approvals: answer failed', item.request_id, choice, failure)
      setNote(problem.note)
      if (problem.stale) setAttempt(count => count + 1)
    } finally {
      setBusy('')
    }
  }

  if (!waiting.length) return note ? <p className="quiet ask-note" role="status">{note}</p> : null

  return (
    <div className="asks">
      {waiting.map(item => (
        <section key={item.request_id} className="note ask" aria-label={heading(item)}>
          <p className="mono status"><span aria-hidden="true" className="dot working" />Waiting for your OK</p>
          <p><strong>{heading(item)}</strong></p>
          <p className="what">{item.command}</p>
          <div className="actions">
            <button type="button" className="pill solid" disabled={offline || Boolean(busy)} onClick={() => void answer(item, 'once')}>
              {busy === `${item.request_id}:once` ? 'Approving…' : 'Approve once'}
            </button>
            <button type="button" className="pill" disabled={offline || Boolean(busy)} onClick={() => void answer(item, 'deny')}>
              {busy === `${item.request_id}:deny` ? 'Declining…' : 'Decline'}
            </button>
          </div>
          {offline && <p className="hint">Answering needs a connection. You can still answer on Slate itself.</p>}
        </section>
      ))}
      {note && <p className="quiet ask-note" role="status">{note}</p>}
    </div>
  )
}
