import assert from 'node:assert/strict'
import test from 'node:test'
import { filterNotes, formatDreamCounts, memoryApi } from '../src/memoryApi.ts'

test('memoryApi sends X-Slate-Request on PUT, DELETE, and dream POST', async () => {
  const calls = []
  const origFetch = globalThis.fetch
  globalThis.fetch = async (url, init) => {
    calls.push({ url, method: init?.method, headers: init?.headers, body: init?.body })
    if (init?.method === 'DELETE') return new Response(null, { status: 204 })
    return new Response(JSON.stringify({ ok: true }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    })
  }
  try {
    await memoryApi.saveNote('preferences/coffee', '# Coffee\n', 'abc123')
    await memoryApi.deleteNote('preferences/coffee', 'abc123')
    await memoryApi.runDream()
    await memoryApi.revertDream('dream-1')
  } finally {
    globalThis.fetch = origFetch
  }
  assert.equal(calls.length, 4)
  assert.equal(calls[0].url, '/api/memory/notes/preferences/coffee')
  assert.equal(calls[0].headers['X-Slate-Request'], '1')
  assert.equal(calls[1].url, '/api/memory/notes/preferences/coffee?expected_revision=abc123')
  assert.equal(calls[1].headers['X-Slate-Request'], '1')
  assert.equal(calls[2].url, '/api/memory/dream')
  assert.equal(calls[2].headers['X-Slate-Request'], '1')
  assert.equal(calls[3].url, '/api/memory/dreams/dream-1/revert')
  assert.equal(calls[3].headers['X-Slate-Request'], '1')
})

test('formatDreamCounts and filterNotes summarize and filter accurately', () => {
  assert.equal(
    formatDreamCounts({
      id: 'd1',
      at: '2026-12-01T09:00:00Z',
      mode: 'llm',
      since: null,
      until: null,
      conversations_read: 2,
      commit_before: 'aaa',
      commit_after: 'bbb',
      summary: 'Consolidated',
      added: ['a'],
      merged: ['m1', 'm2'],
      dropped: ['d'],
      updated_files: ['MEMORY.md'],
      reverted: false,
    }),
    '+1 added, 2 merged, -1 dropped',
  )
  const notes = [
    {
      topic: 'preferences/coffee',
      path: 'preferences/coffee.md',
      is_index: false,
      title: 'Coffee',
      summary: 'Oat milk lattes',
      entry_count: 1,
      explicit_count: 1,
      reads: 2,
      hits: 1,
      last_used_at: null,
      updated_at: '2026-12-01T09:00:00Z',
      revision: 'aaa',
    },
    {
      topic: 'people/family',
      path: 'people/family.md',
      is_index: false,
      title: 'Family',
      summary: 'Sister Maya in Austin',
      entry_count: 1,
      explicit_count: 0,
      reads: 0,
      hits: 0,
      last_used_at: null,
      updated_at: '2026-12-01T09:00:00Z',
      revision: 'aaa',
    },
  ]
  assert.equal(filterNotes(notes, 'oat').length, 1)
  assert.equal(filterNotes(notes, 'austin')[0].topic, 'people/family')
})
