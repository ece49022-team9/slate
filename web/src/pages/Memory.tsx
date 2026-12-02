import { useCallback, useEffect, useState } from 'react'
import { ApiError, NetworkError } from '../api.ts'
import { events } from '../events.ts'
import {
  filterNotes,
  formatDreamCounts,
  memoryApi,
  type MemoryNoteDetail,
  type MemoryOverview,
} from '../memoryApi.ts'
import { useOfflineHint } from '../ui/hint.ts'
import { Label } from '../ui/Label.tsx'

function shortTime(iso: string | null): string {
  if (!iso) return 'Never'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  })
}

export function Memory({ offline }: { offline: boolean }) {
  const [overview, setOverview] = useState<MemoryOverview | undefined>(undefined)
  const [tab, setTab] = useState<'notes' | 'dreams'>('notes')
  const [query, setQuery] = useState('')
  const [openTopic, setOpenTopic] = useState<string | null>(null)
  const [detail, setDetail] = useState<MemoryNoteDetail | null>(null)
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [creating, setCreating] = useState(false)
  const [newTopic, setNewTopic] = useState('')
  const [newContent, setNewContent] = useState('')
  const [openDream, setOpenDream] = useState<string | null>(null)
  const [confirmRevert, setConfirmRevert] = useState<string | null>(null)
  const [dreaming, setDreaming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const loadOverview = useCallback(async () => {
    try {
      const data = await memoryApi.overview()
      setOverview(data)
      setError('')
    } catch (failure) {
      if (failure instanceof NetworkError) return
      setError(String((failure as Error).message ?? failure))
    }
  }, [])

  const loadNote = useCallback(async (topic: string) => {
    try {
      const note = await memoryApi.note(topic)
      setDetail(note)
      setDraft(note.content)
      setError('')
    } catch (failure) {
      if (failure instanceof NetworkError) return
      setError(String((failure as Error).message ?? failure))
    }
  }, [])

  useEffect(() => {
    let active = true
    if (!offline) {
      memoryApi.overview()
        .then(data => {
          if (!active) return
          setOverview(data)
          setError('')
        })
        .catch(failure => {
          if (!active || failure instanceof NetworkError) return
          setError(String((failure as Error).message ?? failure))
        })
    }
    const unsubscribe = events.subscribe(event => {
      if (event.type === 'memory' || event.type === 'reconnect') {
        void loadOverview()
        if (openTopic && !editing) void loadNote(openTopic)
      }
    })
    return () => {
      active = false
      unsubscribe()
    }
  }, [offline, loadOverview, loadNote, openTopic, editing])

  useOfflineHint(
    offline ? 'Memory notes and dream runs need a connection to load or change.' : '',
  )

  const toggleNote = (topic: string) => {
    if (openTopic === topic) {
      setOpenTopic(null)
      setDetail(null)
      setEditing(false)
      setConfirmDelete(false)
      return
    }
    setOpenTopic(topic)
    setDetail(null)
    setEditing(false)
    setConfirmDelete(false)
    void loadNote(topic)
  }

  const saveEdit = async () => {
    if (!detail) return
    setBusy(true)
    setError('')
    try {
      const saved = await memoryApi.saveNote(detail.topic, draft, detail.revision)
      setDetail(saved)
      setDraft(saved.content)
      setEditing(false)
      await loadOverview()
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409) {
        setError('Memory changed while you were editing. Reloaded the latest note below.')
        await loadNote(detail.topic)
        await loadOverview()
      } else {
        setError(
          failure instanceof NetworkError
            ? 'Could not save because the connection dropped.'
            : String((failure as Error).message ?? failure),
        )
      }
    } finally {
      setBusy(false)
    }
  }

  const createNote = async () => {
    const topic = newTopic.trim()
    const text = newContent.trim()
    if (!topic || !text) return
    setBusy(true)
    setError('')
    try {
      const normalizedBody = text.startsWith('#') || text.startsWith('-')
        ? text
        : `# ${topic.split('/').pop()}\n\n- ${text} [source: user:web; explicit: true]\n`
      const created = await memoryApi.saveNote(topic, normalizedBody)
      setCreating(false)
      setNewTopic('')
      setNewContent('')
      setOpenTopic(created.topic)
      setDetail(created)
      setDraft(created.content)
      await loadOverview()
    } catch (failure) {
      setError(
        failure instanceof NetworkError
          ? 'Could not save because the connection dropped.'
          : String((failure as Error).message ?? failure),
      )
    } finally {
      setBusy(false)
    }
  }

  const removeNote = async () => {
    if (!detail || detail.is_index) return
    setBusy(true)
    setError('')
    try {
      await memoryApi.deleteNote(detail.topic, detail.revision)
      setOpenTopic(null)
      setDetail(null)
      setConfirmDelete(false)
      await loadOverview()
    } catch (failure) {
      setError(
        failure instanceof NetworkError
          ? 'Could not delete because the connection dropped.'
          : String((failure as Error).message ?? failure),
      )
    } finally {
      setBusy(false)
    }
  }

  const triggerDream = async () => {
    setDreaming(true)
    setError('')
    try {
      const run = await memoryApi.runDream()
      setOpenDream(run.id)
      await loadOverview()
      if (openTopic) await loadNote(openTopic)
    } catch (failure) {
      setError(
        failure instanceof NetworkError
          ? 'Could not run dreaming because the connection dropped.'
          : String((failure as Error).message ?? failure),
      )
    } finally {
      setDreaming(false)
    }
  }

  const revertDream = async (dreamId: string) => {
    setBusy(true)
    setError('')
    try {
      await memoryApi.revertDream(dreamId)
      setConfirmRevert(null)
      await loadOverview()
      if (openTopic) await loadNote(openTopic)
    } catch (failure) {
      setError(
        failure instanceof NetworkError
          ? 'Could not revert because the connection dropped.'
          : String((failure as Error).message ?? failure),
      )
    } finally {
      setBusy(false)
    }
  }

  if (!overview) {
    if (error) return <p className="error" role="alert">{error}</p>
    if (offline) return <><Label tone="off">Offline</Label><h1>Memory</h1></>
    return null
  }

  const indexNote = overview.notes.find(n => n.is_index)
  const topicNotes = filterNotes(overview.notes.filter(n => !n.is_index), query)

  return (
    <>
      <Label tone={overview.stats.note_count > 0 ? 'good' : 'idle'}>
        {overview.stats.note_count} {overview.stats.note_count === 1 ? 'note' : 'notes'}{' '}
        <span className="dim">
          {overview.stats.last_dream_at
            ? `last dream ${shortTime(overview.stats.last_dream_at)}`
            : 'no dream runs yet'}
        </span>
      </Label>
      <h1>Memory</h1>
      <p className="quiet">
        Preferences, people, places, and lessons Slate carries across conversations.
      </p>

      <div className="tabs" role="tablist" aria-label="Memory sections">
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'notes'}
          onClick={() => setTab('notes')}
        >
          Notes ({overview.stats.note_count})
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'dreams'}
          onClick={() => setTab('dreams')}
        >
          Dream runs ({overview.stats.dream_count})
        </button>
      </div>

      {error && <p className="error" role="alert">{error}</p>}

      {tab === 'notes' && (
        <>
          <div className="mem-toolbar">
            <input
              type="search"
              placeholder="Filter notes..."
              aria-label="Filter notes"
              value={query}
              onChange={event => setQuery(event.target.value)}
            />
            <button
              type="button"
              className="pill"
              disabled={offline || creating}
              onClick={() => {
                setCreating(true)
                setOpenTopic(null)
              }}
            >
              New note
            </button>
          </div>

          {creating && (
            <div className="note">
              <form
                onSubmit={event => {
                  event.preventDefault()
                  void createNote()
                }}
              >
                <label htmlFor="new-topic">Topic path</label>
                <input
                  id="new-topic"
                  placeholder="preferences/coffee"
                  value={newTopic}
                  onChange={event => setNewTopic(event.target.value)}
                  autoFocus
                />
                <label htmlFor="new-content">Note content</label>
                <textarea
                  id="new-content"
                  placeholder="Prefers oat milk lattes with no sugar"
                  value={newContent}
                  onChange={event => setNewContent(event.target.value)}
                />
                <div className="actions">
                  <button
                    type="submit"
                    className="pill solid"
                    disabled={offline || busy || !newTopic.trim() || !newContent.trim()}
                  >
                    Save note
                  </button>
                  <button
                    type="button"
                    className="pill"
                    onClick={() => setCreating(false)}
                  >
                    Cancel
                  </button>
                </div>
              </form>
            </div>
          )}

          <ul className="tiles">
            {indexNote && (
              <li className={openTopic === indexNote.topic ? 'open' : undefined}>
                <button
                  type="button"
                  className="tile"
                  aria-expanded={openTopic === indexNote.topic}
                  onClick={() => toggleNote(indexNote.topic)}
                >
                  <span aria-hidden="true" className="dot good" />
                  <span className="grow">MEMORY.md</span>
                  <span className="meta">Index</span>
                </button>
                {openTopic === indexNote.topic && detail && (
                  <div className="body">
                    {editing ? (
                      <>
                        <textarea
                          aria-label="Edit MEMORY.md"
                          value={draft}
                          onChange={event => setDraft(event.target.value)}
                        />
                        <div className="actions">
                          <button
                            type="button"
                            className="pill solid"
                            disabled={offline || busy}
                            onClick={() => void saveEdit()}
                          >
                            Save changes
                          </button>
                          <button
                            type="button"
                            className="pill"
                            onClick={() => {
                              setEditing(false)
                              setDraft(detail.content)
                            }}
                          >
                            Cancel
                          </button>
                        </div>
                      </>
                    ) : (
                      <>
                        <pre className="bundle-code" style={{ whiteSpace: 'pre-wrap' }}>
                          {detail.content}
                        </pre>
                        <div className="actions">
                          <button
                            type="button"
                            className="pill"
                            disabled={offline}
                            onClick={() => setEditing(true)}
                          >
                            Edit index
                          </button>
                        </div>
                      </>
                    )}
                  </div>
                )}
              </li>
            )}

            {topicNotes.map(note => {
              const isOpen = openTopic === note.topic
              const uses = note.reads + note.hits
              return (
                <li key={note.topic} className={isOpen ? 'open' : undefined}>
                  <button
                    type="button"
                    className="tile"
                    aria-expanded={isOpen}
                    onClick={() => toggleNote(note.topic)}
                  >
                    <span className="grow">
                      {note.title}{' '}
                      <span className="meta" style={{ marginLeft: '0.4rem' }}>
                        {note.topic}
                      </span>
                    </span>
                    <span className="meta">
                      {note.entry_count}{' '}
                      {note.entry_count === 1 ? 'entry' : 'entries'}
                      {uses > 0 ? ` · ${uses}x` : ''}
                    </span>
                  </button>
                  {isOpen && detail && detail.topic === note.topic && (
                    <div className="body">
                      {editing ? (
                        <>
                          <textarea
                            aria-label={`Edit ${note.topic}`}
                            value={draft}
                            onChange={event => setDraft(event.target.value)}
                          />
                          <div className="actions">
                            <button
                              type="button"
                              className="pill solid"
                              disabled={offline || busy}
                              onClick={() => void saveEdit()}
                            >
                              Save changes
                            </button>
                            <button
                              type="button"
                              className="pill"
                              onClick={() => {
                                setEditing(false)
                                setDraft(detail.content)
                              }}
                            >
                              Cancel
                            </button>
                          </div>
                        </>
                      ) : (
                        <>
                          {detail.entries.length > 0 ? (
                            <ul className="mem-entries">
                              {detail.entries.map((entry, idx) => (
                                <li key={`${idx}-${entry.text.slice(0, 24)}`}>
                                  <div className="mem-entry-text">{entry.text}</div>
                                  <div className="mem-entry-meta">
                                    {entry.explicit && (
                                      <span className="mem-tag">explicit</span>
                                    )}
                                    {entry.source && <span>{entry.source}</span>}
                                    {entry.added && <span>{entry.added}</span>}
                                  </div>
                                </li>
                              ))}
                            </ul>
                          ) : (
                            <pre className="bundle-code" style={{ whiteSpace: 'pre-wrap' }}>
                              {detail.content}
                            </pre>
                          )}

                          {confirmDelete ? (
                            <>
                              <p className="hint">
                                Delete {note.topic} and remove it from MEMORY.md?
                              </p>
                              <div className="actions">
                                <button
                                  type="button"
                                  className="pill solid danger-solid"
                                  disabled={offline || busy}
                                  onClick={() => void removeNote()}
                                >
                                  Delete note
                                </button>
                                <button
                                  type="button"
                                  className="pill"
                                  onClick={() => setConfirmDelete(false)}
                                >
                                  Keep it
                                </button>
                              </div>
                            </>
                          ) : (
                            <div className="actions">
                              <button
                                type="button"
                                className="pill"
                                disabled={offline}
                                onClick={() => setEditing(true)}
                              >
                                Edit
                              </button>
                              <button
                                type="button"
                                className="text danger"
                                disabled={offline}
                                onClick={() => setConfirmDelete(true)}
                              >
                                Delete
                              </button>
                            </div>
                          )}
                        </>
                      )}
                    </div>
                  )}
                </li>
              )
            })}
          </ul>

          {topicNotes.length === 0 && (
            <p className="hint" style={{ marginTop: '1.25rem' }}>
              {query.trim()
                ? 'No notes match that filter.'
                : 'No topic notes yet. Slate saves preferences and lessons as you talk.'}
            </p>
          )}
        </>
      )}

      {tab === 'dreams' && (
        <>
          <div className="actions" style={{ marginTop: '0.5rem', marginBottom: '1.25rem' }}>
            <button
              type="button"
              className="pill solid"
              disabled={offline || dreaming}
              onClick={() => void triggerDream()}
            >
              {dreaming ? 'Dreaming...' : 'Dream now'}
            </button>
          </div>

          {overview.dreams.length === 0 ? (
            <div className="note">
              <p>
                No dream runs yet. Dreaming runs daily to merge overlaps, add missed
                lessons, and clear transient clutter while keeping your explicit
                preferences and source links.
              </p>
            </div>
          ) : (
            <ul className="tiles">
              {overview.dreams.map(run => {
                const isOpen = openDream === run.id
                const canRevert = !run.reverted && run.commit_before !== run.commit_after
                return (
                  <li key={run.id} className={isOpen ? 'open' : undefined}>
                    <button
                      type="button"
                      className="tile"
                      aria-expanded={isOpen}
                      onClick={() => {
                        setOpenDream(isOpen ? null : run.id)
                        setConfirmRevert(null)
                      }}
                    >
                      <span
                        aria-hidden="true"
                        className={`dot ${run.reverted ? 'off' : 'good'}`}
                      />
                      <span className="grow">{shortTime(run.at)}</span>
                      <span className="meta">
                        {run.reverted ? 'Reverted' : formatDreamCounts(run)}
                      </span>
                    </button>
                    {isOpen && (
                      <div className="body">
                        <p style={{ fontSize: '15px', lineHeight: '21px', marginBottom: '0.5rem', overflowWrap: 'anywhere' }}>
                          {run.summary}
                        </p>
                        <p className="hint" style={{ marginTop: 0 }}>
                          {run.conversations_read}{' '}
                          {run.conversations_read === 1 ? 'conversation' : 'conversations'} ·{' '}
                          {run.mode}
                        </p>
                        {run.added.length > 0 && (
                          <>
                            <div className="mem-sub">Added</div>
                            <ul className="mem-list">
                              {run.added.map((item, idx) => (
                                <li key={`a-${idx}`}>{item}</li>
                              ))}
                            </ul>
                          </>
                        )}
                        {run.merged.length > 0 && (
                          <>
                            <div className="mem-sub">Merged</div>
                            <ul className="mem-list">
                              {run.merged.map((item, idx) => (
                                <li key={`m-${idx}`}>{item}</li>
                              ))}
                            </ul>
                          </>
                        )}
                        {run.dropped.length > 0 && (
                          <>
                            <div className="mem-sub">Dropped</div>
                            <ul className="mem-list">
                              {run.dropped.map((item, idx) => (
                                <li key={`d-${idx}`}>{item}</li>
                              ))}
                            </ul>
                          </>
                        )}
                        {run.updated_files.length > 0 && (
                          <>
                            <div className="mem-sub">Updated files</div>
                            <p className="bundle-code">{run.updated_files.join(', ')}</p>
                          </>
                        )}
                        <p className="hint">
                          Commit {run.commit_before.slice(0, 7)} to{' '}
                          {run.commit_after.slice(0, 7)}
                        </p>
                        {canRevert && (
                          confirmRevert === run.id ? (
                            <div className="actions">
                              <button
                                type="button"
                                className="pill solid danger-solid"
                                disabled={offline || busy}
                                onClick={() => void revertDream(run.id)}
                              >
                                Confirm revert
                              </button>
                              <button
                                type="button"
                                className="pill"
                                onClick={() => setConfirmRevert(null)}
                              >
                                Cancel
                              </button>
                            </div>
                          ) : (
                            <div className="actions">
                              <button
                                type="button"
                                className="pill"
                                disabled={offline}
                                onClick={() => setConfirmRevert(run.id)}
                              >
                                Revert dream
                              </button>
                            </div>
                          )
                        )}
                      </div>
                    )}
                  </li>
                )
              })}
            </ul>
          )}
        </>
      )}
    </>
  )
}
