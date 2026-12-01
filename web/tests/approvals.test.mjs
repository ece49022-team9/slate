import assert from 'node:assert/strict'
import test from 'node:test'
import fc from 'fast-check'
import { ApiError, NetworkError } from '../src/api.ts'
import { answered, answerProblem, approvals, heading } from '../src/approvals/answers.ts'

const item = { request_id: 'q/1', run_id: 'run-7', command: 'Send an email to Maria', created_at: 1, task_id: null, turn_id: 't1', title: null }

function recordFetch(status, body) {
  const calls = []
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init })
    return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
  }
  return calls
}

test('answering posts the exact run and choice with the change header to the owner route', async () => {
  const calls = recordFetch(200, { request_id: 'q/1', state: 'approved' })
  const result = await approvals.answer(item, 'once')
  assert.deepEqual(result, { request_id: 'q/1', state: 'approved' })
  assert.equal(calls[0].url, '/api/owner/approvals/q%2F1')
  assert.equal(calls[0].init.method, 'POST')
  assert.equal(calls[0].init.credentials, 'same-origin')
  assert.equal(calls[0].init.headers['X-Slate-Request'], '1')
  assert.deepEqual(JSON.parse(calls[0].init.body), { run_id: 'run-7', choice: 'once' })
})

test('listing reads the owner route without the change header', async () => {
  const calls = recordFetch(200, { approvals: [item] })
  assert.deepEqual(await approvals.list(), { approvals: [item] })
  assert.equal(calls[0].url, '/api/owner/approvals')
  assert.equal(calls[0].init.headers['X-Slate-Request'], undefined)
})

test('a moot answer says nothing changed and asks for a fresh list', () => {
  const problem = answerProblem(new ApiError(409, 'That approval no longer applies: it was already approved'))
  assert.equal(problem.note, 'That request had already moved on, so nothing changed: it was already approved.')
  assert.equal(problem.stale, true)
})

test('a dropped connection or a server failure asks to try again and keeps the card', () => {
  for (const failure of [new NetworkError('offline'), new ApiError(502, 'The agent did not take the approval'), new ApiError(500, 'Internal Server Error')]) {
    const problem = answerProblem(failure)
    assert.match(problem.note, /Try again\.$/)
    assert.equal(problem.stale, false)
  }
})

test('every failure gives one plain sentence to show', () => {
  assert.equal(answerProblem(new ApiError(409, ' ')).note, 'That request had already moved on, so nothing changed: nothing was waiting for it.')
  assert.equal(answerProblem(new ApiError(422, '  ')).note, 'Your answer didn’t go through. Try again.')
  fc.assert(fc.property(fc.integer({ min: 400, max: 599 }), fc.oneof(fc.string(), fc.stringMatching(/^\s*$/)), (status, said) => {
    const problem = answerProblem(new ApiError(status, said))
    assert.ok(problem.note.trim().length > 0)
    assert.doesNotMatch(problem.note, /\.\.$/)
  }))
})

test('confirmations and headings say what happened in plain words', () => {
  assert.equal(answered('once'), 'Approved once. Slate is carrying on.')
  assert.equal(answered('deny'), 'Declined. Slate won’t do it.')
  assert.equal(heading(item), 'Slate needs your OK')
  assert.equal(heading({ ...item, title: 'Email Maria the notes' }), 'Slate needs your OK for “Email Maria the notes”')
})
