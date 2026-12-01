import { ApiError, NetworkError, call } from '../api.ts'

export type Waiting = {
  request_id: string
  run_id: string
  command: string
  created_at: number
  task_id: string | null
  turn_id: string | null
  title: string | null
}

export type Choice = 'once' | 'deny'

export const approvals = {
  list: () => call<{ approvals: Waiting[] }>('GET', '/owner/approvals'),
  answer: (item: Waiting, choice: Choice) =>
    call<{ request_id: string; state: string }>('POST', `/owner/approvals/${encodeURIComponent(item.request_id)}`, { run_id: item.run_id, choice }),
}

export function answered(choice: Choice): string {
  return choice === 'once' ? 'Approved once. Slate is carrying on.' : 'Declined. Slate won’t do it.'
}

export function answerProblem(failure: unknown): { note: string; stale: boolean } {
  if (failure instanceof NetworkError) return { note: 'Your answer didn’t reach Slate because the connection dropped. Try again.', stale: false }
  if (failure instanceof ApiError && failure.status === 409) {
    const why = failure.message.replace(/^That approval no longer applies: /, '').trim().replace(/\.$/, '') || 'nothing was waiting for it'
    return { note: `That request had already moved on, so nothing changed: ${why}.`, stale: true }
  }
  if (failure instanceof ApiError && failure.status >= 500) return { note: 'Slate couldn’t pass your answer on. Try again.', stale: false }
  return { note: String((failure as Error)?.message ?? '').trim() || 'Your answer didn’t go through. Try again.', stale: false }
}

export function heading(item: Waiting): string {
  return item.title ? `Slate needs your OK for “${item.title}”` : 'Slate needs your OK'
}
