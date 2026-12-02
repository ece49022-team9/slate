import { call } from './api.ts'

export type MemoryEntry = {
  text: string
  source: string
  added: string
  explicit: boolean
  meta: Record<string, string>
}

export type MemoryNoteSummary = {
  topic: string
  path: string
  is_index: boolean
  title: string
  summary: string
  entry_count: number
  explicit_count: number
  reads: number
  hits: number
  last_used_at: string | null
  updated_at: string
  revision: string
}

export type MemoryNoteDetail = {
  topic: string
  path: string
  is_index: boolean
  title: string
  content: string
  entries: MemoryEntry[]
  links: string[]
  reads: number
  hits: number
  last_used_at: string | null
  updated_at: string
  revision: string
}

export type DreamRun = {
  id: string
  at: string
  mode: string
  since: string | null
  until: string | null
  conversations_read: number
  commit_before: string
  commit_after: string
  summary: string
  added: string[]
  merged: string[]
  dropped: string[]
  updated_files: string[]
  reverted: boolean
  reverted_at?: string
  revert_commit?: string
}

export type MemoryOverview = {
  revision: string
  index: string
  notes: MemoryNoteSummary[]
  dreams: DreamRun[]
  stats: {
    note_count: number
    entry_count: number
    dream_count: number
    last_dream_at: string | null
  }
}

function encodeTopic(topic: string): string {
  return topic.split('/').map(encodeURIComponent).join('/')
}

export function formatDreamCounts(run: DreamRun): string {
  const parts: string[] = []
  if (run.added.length) parts.push(`+${run.added.length} added`)
  if (run.merged.length) parts.push(`${run.merged.length} merged`)
  if (run.dropped.length) parts.push(`-${run.dropped.length} dropped`)
  return parts.length ? parts.join(', ') : 'No changes'
}

export function filterNotes(notes: MemoryNoteSummary[], query: string): MemoryNoteSummary[] {
  const q = query.trim().toLowerCase()
  if (!q) return notes
  return notes.filter(
    note =>
      note.topic.toLowerCase().includes(q) ||
      note.title.toLowerCase().includes(q) ||
      note.summary.toLowerCase().includes(q),
  )
}

export const memoryApi = {
  overview: () => call<MemoryOverview>('GET', '/memory'),
  note: (topic: string) => call<MemoryNoteDetail>('GET', `/memory/notes/${encodeTopic(topic)}`),
  saveNote: (topic: string, content: string, expected_revision?: string) =>
    call<MemoryNoteDetail>('PUT', `/memory/notes/${encodeTopic(topic)}`, {
      content,
      ...(expected_revision ? { expected_revision } : {}),
    }),
  deleteNote: (topic: string, expected_revision?: string) =>
    call<void>(
      'DELETE',
      `/memory/notes/${encodeTopic(topic)}${expected_revision ? `?expected_revision=${encodeURIComponent(expected_revision)}` : ''}`,
    ),
  runDream: () => call<DreamRun>('POST', '/memory/dream', {}),
  revertDream: (id: string) =>
    call<DreamRun>('POST', `/memory/dreams/${encodeURIComponent(id)}/revert`),
}
