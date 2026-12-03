import assert from 'node:assert/strict'
import test from 'node:test'
import {
  relativeTime,
  statusDot,
  statusLabel,
  taskHistory,
  taskScreenUrl,
} from '../src/tasks/history.ts'

test('taskHistory.list fetches the owner tasks endpoint without change header', async () => {
  const calls = []
  const payload = {
    tasks: [
      {
        id: 't1',
        title: 'Send status email',
        request: 'Send status email to team',
        kind: 'background',
        status: 'successful',
        state: 'finished',
        summary: 'Sent weekly update.',
        verification: {
          status: 'successful',
          result: 'Verified against tool output: msg-42',
          reason: null,
          evidence: 'msg-42',
        },
        created_at: 1000,
        ended_at: 1015,
      },
    ],
    active: [],
  }
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init })
    return new Response(JSON.stringify(payload), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    })
  }
  const result = await taskHistory.list()
  assert.deepEqual(result, payload)
  assert.equal(calls.length, 1)
  assert.equal(calls[0].url, '/api/owner/tasks')
  assert.equal(calls[0].init.method, 'GET')
  assert.equal(calls[0].init.credentials, 'same-origin')
  assert.equal(calls[0].init.headers['X-Slate-Request'], undefined)
})

test('statusLabel and statusDot map all four TIDR #36 task states cleanly', () => {
  assert.equal(statusLabel('pending'), 'Pending')
  assert.equal(statusLabel('successful'), 'Successful')
  assert.equal(statusLabel('failed'), 'Failed')
  assert.equal(statusLabel('unverified'), 'Unverified')

  assert.equal(statusDot('pending'), 'working')
  assert.equal(statusDot('successful'), 'good')
  assert.equal(statusDot('failed'), 'bad')
  assert.equal(statusDot('unverified'), 'warn')
})

test('relativeTime formats recent and older completion timestamps concisely', () => {
  const nowMs = 1_700_000_000_000
  assert.equal(relativeTime(1_700_000_000 - 15, nowMs), 'Just now')
  assert.equal(relativeTime(1_700_000_000 - 180, nowMs), '3m ago')
  assert.equal(relativeTime(1_700_000_000 - 7200, nowMs), '2h ago')
  assert.equal(relativeTime(1_700_000_000 - 172800, nowMs), '2d ago')
  assert.equal(relativeTime(1_700_000_000 + 30, nowMs), 'Just now')
})

test('taskScreenUrl builds the owner task screen endpoint path', () => {
  assert.equal(taskScreenUrl('t123'), '/api/owner/tasks/t123/screen.png')
  assert.equal(taskScreenUrl('task with space'), '/api/owner/tasks/task%20with%20space/screen.png')
})
