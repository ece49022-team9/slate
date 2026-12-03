import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { NetworkError } from '../api.ts'
import { useOfflineHint } from '../ui/hint.ts'
import { Label } from '../ui/Label.tsx'
import {
  createVaultItem,
  deleteVaultItem,
  listVault,
  verifyVaultItem,
  type VaultItem,
  type VaultKind,
} from '../vaultApi.ts'

function formatSavedTime(seconds: number): string {
  const date = new Date(seconds * 1000)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  })
}

function VaultRow({
  item,
  offline,
  removing,
  verifying,
  verifiedLength,
  onVerify,
  onRemove,
}: {
  item: VaultItem
  offline: boolean
  removing: boolean
  verifying: boolean
  verifiedLength: number | undefined
  onVerify: (item: VaultItem) => void
  onRemove: (item: VaultItem) => void
}) {
  return (
    <li
      style={{
        padding: '16px 20px',
        borderRadius: '24px',
        background: 'var(--tile)',
        display: 'flex',
        flexDirection: 'column',
        gap: '0.5rem',
      }}
    >
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: '0.4rem 0.75rem',
        }}
      >
        <div
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            alignItems: 'center',
            gap: '0.55rem',
            minWidth: 0,
          }}
        >
          <span
            className="mono"
            style={{
              fontSize: '11px',
              padding: '3px 8px',
              borderRadius: '9999px',
              border: '1px solid var(--line)',
              background: 'var(--page)',
              lineHeight: 1.2,
            }}
          >
            {item.kind === 'login' ? 'LOGIN' : 'SECRET'}
          </span>
          <span
            style={{
              fontSize: '17px',
              fontWeight: 500,
              overflowWrap: 'anywhere',
            }}
          >
            {item.label}
          </span>
        </div>
        <span
          className="hint"
          style={{ margin: 0, fontSize: '13px', whiteSpace: 'nowrap' }}
        >
          {formatSavedTime(item.updated_at)}
        </span>
      </div>

      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          gap: '0.25rem 0.9rem',
          fontSize: '14px',
          lineHeight: '20px',
          color: 'var(--muted)',
          overflowWrap: 'anywhere',
        }}
      >
        {item.kind === 'login' ? (
          <>
            <span>{item.site}</span>
            <span>{item.username}</span>
          </>
        ) : (
          <>
            <span
              className="mono"
              style={{ fontSize: '12px', textTransform: 'none', color: 'var(--ink-soft)' }}
            >
              {item.key_name}
            </span>
            {item.notes && <span>{item.notes}</span>}
          </>
        )}
      </div>

      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: '0.5rem',
          marginTop: '0.1rem',
        }}
      >
        <div
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            alignItems: 'center',
            gap: '0.6rem',
          }}
        >
          <span
            className="mono"
            aria-label="Encrypted secret"
            style={{ fontSize: '13px', letterSpacing: '0.14em', color: 'var(--muted)' }}
          >
            {item.masked_preview}
          </span>
          {verifiedLength !== undefined && (
            <span
              className="mono"
              role="status"
              style={{
                fontSize: '11px',
                color: 'var(--good-ink)',
                letterSpacing: '0.04em',
              }}
            >
              Verified ({verifiedLength} chars)
            </span>
          )}
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
          <button
            type="button"
            className="text"
            style={{ padding: '4px 2px', fontSize: '14px' }}
            disabled={offline || verifying || removing}
            onClick={() => onVerify(item)}
          >
            {verifying ? 'Verifying...' : 'Verify'}
          </button>
          <button
            type="button"
            className="text danger"
            style={{ padding: '4px 2px', fontSize: '14px' }}
            aria-label={`Remove ${item.label}`}
            disabled={offline || removing || verifying}
            onClick={() => onRemove(item)}
          >
            {removing ? 'Removing...' : 'Remove'}
          </button>
        </div>
      </div>
    </li>
  )
}

export function Vault({ offline }: { offline: boolean }) {
  const [items, setItems] = useState<VaultItem[] | undefined>(undefined)
  const [kind, setKind] = useState<VaultKind>('login')
  const [label, setLabel] = useState('')
  const [site, setSite] = useState('')
  const [username, setUsername] = useState('')
  const [keyName, setKeyName] = useState('')
  const [notes, setNotes] = useState('')
  const [secret, setSecret] = useState('')
  const [showSecret, setShowSecret] = useState(false)
  const [busy, setBusy] = useState(false)
  const [removingId, setRemovingId] = useState<string | null>(null)
  const [verifyingId, setVerifyingId] = useState<string | null>(null)
  const [verified, setVerified] = useState<Record<string, number>>({})
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')

  const loadItems = useCallback(async () => {
    try {
      const next = await listVault()
      setItems(next)
      setError('')
    } catch (failure) {
      if (failure instanceof NetworkError) return
      setError(String((failure as Error).message ?? failure))
    }
  }, [])

  useEffect(() => {
    let active = true
    if (!offline) {
      listVault()
        .then(next => {
          if (!active) return
          setItems(next)
          setError('')
        })
        .catch(failure => {
          if (!active || failure instanceof NetworkError) return
          setError(String((failure as Error).message ?? failure))
        })
    }
    return () => {
      active = false
    }
  }, [offline])

  useOfflineHint(
    offline ? 'Vault items need a connection to load or change.' : '',
  )

  const switchKind = (next: VaultKind) => {
    setKind(next)
    setShowSecret(false)
    setNotice('')
    setError('')
  }

  const canSubmit =
    !offline &&
    !busy &&
    label.trim().length > 0 &&
    secret.length > 0 &&
    (kind === 'login'
      ? site.trim().length > 0 && username.trim().length > 0
      : keyName.trim().length > 0)

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault()
    if (!canSubmit) return
    setBusy(true)
    setNotice('')
    setError('')
    try {
      const created =
        kind === 'login'
          ? await createVaultItem({
              kind: 'login',
              label: label.trim(),
              site: site.trim(),
              username: username.trim(),
              secret,
            })
          : await createVaultItem({
              kind: 'secret',
              label: label.trim(),
              key_name: keyName.trim(),
              notes: notes.trim(),
              secret,
            })
      setLabel('')
      setSite('')
      setUsername('')
      setKeyName('')
      setNotes('')
      setSecret('')
      setShowSecret(false)
      setNotice(`Saved ${created.label} to your encrypted vault.`)
      await loadItems()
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

  const handleRemove = async (item: VaultItem) => {
    setRemovingId(item.id)
    setNotice('')
    setError('')
    try {
      await deleteVaultItem(item.id)
      setVerified(prev => {
        if (!(item.id in prev)) return prev
        const next = { ...prev }
        delete next[item.id]
        return next
      })
      setNotice(`Removed ${item.label}.`)
      await loadItems()
    } catch (failure) {
      setError(
        failure instanceof NetworkError
          ? 'Could not remove because the connection dropped.'
          : String((failure as Error).message ?? failure),
      )
    } finally {
      setRemovingId(null)
    }
  }

  const handleVerify = async (item: VaultItem) => {
    setVerifyingId(item.id)
    setError('')
    try {
      const result = await verifyVaultItem(item.id)
      if (result.ok) {
        setVerified(prev => ({ ...prev, [item.id]: result.length }))
      }
    } catch (failure) {
      setError(
        failure instanceof NetworkError
          ? 'Could not verify because the connection dropped.'
          : String((failure as Error).message ?? failure),
      )
    } finally {
      setVerifyingId(null)
    }
  }

  const logins = (items ?? []).filter(item => item.kind === 'login')
  const secrets = (items ?? []).filter(item => item.kind === 'secret')
  const count = items?.length ?? 0

  return (
    <>
      <Label tone={offline && items === undefined ? 'off' : count > 0 ? 'good' : 'idle'}>
        {items === undefined
          ? offline
            ? 'Offline'
            : 'Encrypted cloud vault'
          : `${logins.length} ${logins.length === 1 ? 'password' : 'passwords'}, ${secrets.length} ${secrets.length === 1 ? 'secret' : 'secrets'}`}
      </Label>
      <h1>Vault</h1>

      <div className="note" role="note">
        <p>
          Encrypted in your cloud vault. Your Slate agent can list and use these items during tasks, while never storing them on the hardware device or repeating passwords aloud.
        </p>
      </div>

      <div className="tabs" role="tablist" aria-label="Vault item type">
        <button
          type="button"
          role="tab"
          aria-selected={kind === 'login'}
          onClick={() => switchKind('login')}
        >
          Site login
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={kind === 'secret'}
          onClick={() => switchKind('secret')}
        >
          Secret
        </button>
      </div>

      <form onSubmit={event => void handleSubmit(event)}>
        <label htmlFor="vault-label">Label</label>
        <input
          id="vault-label"
          type="text"
          value={label}
          placeholder={kind === 'login' ? 'Purdue Brightspace' : 'OpenAI Key'}
          autoComplete="off"
          disabled={offline || busy}
          onChange={event => setLabel(event.target.value)}
        />

        {kind === 'login' ? (
          <>
            <label htmlFor="vault-site">Site or domain</label>
            <input
              id="vault-site"
              type="text"
              value={site}
              placeholder="purdue.brightspace.com"
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              disabled={offline || busy}
              onChange={event => setSite(event.target.value)}
            />
            <label htmlFor="vault-username">Username or email</label>
            <input
              id="vault-username"
              type="text"
              value={username}
              placeholder="you@purdue.edu"
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              disabled={offline || busy}
              onChange={event => setUsername(event.target.value)}
            />
          </>
        ) : (
          <>
            <label htmlFor="vault-key-name">Key name</label>
            <input
              id="vault-key-name"
              type="text"
              value={keyName}
              placeholder="MY_API_KEY"
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              disabled={offline || busy}
              onChange={event => setKeyName(event.target.value)}
            />
            <label htmlFor="vault-notes">Notes (optional)</label>
            <input
              id="vault-notes"
              type="text"
              value={notes}
              placeholder="Personal account key"
              autoComplete="off"
              disabled={offline || busy}
              onChange={event => setNotes(event.target.value)}
            />
          </>
        )}

        <label htmlFor="vault-secret">
          {kind === 'login' ? 'Password' : 'Secret value'}
        </label>
        <div className="field">
          <input
            id="vault-secret"
            type={showSecret ? 'text' : 'password'}
            value={secret}
            placeholder={kind === 'login' ? 'Enter password' : 'Paste secret value'}
            autoComplete="new-password"
            disabled={offline || busy}
            onChange={event => setSecret(event.target.value)}
          />
          <button
            type="button"
            disabled={offline || busy}
            onClick={() => setShowSecret(value => !value)}
          >
            {showSecret ? 'Hide' : 'Show'}
          </button>
        </div>

        <div className="actions" style={{ marginTop: '1.25rem' }}>
          <button
            type="submit"
            className="pill solid"
            disabled={!canSubmit}
          >
            {busy ? 'Encrypting...' : kind === 'login' ? 'Save password' : 'Save secret'}
          </button>
        </div>
      </form>

      {notice && (
        <p className="hint" role="status" style={{ marginTop: '1rem' }}>
          {notice}
        </p>
      )}
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}

      <h2>Passwords</h2>
      {items === undefined ? (
        offline ? (
          <p className="hint">Passwords will appear once you reconnect.</p>
        ) : null
      ) : logins.length === 0 ? (
        <div className="note">
          <p>No site logins saved yet. Add a password above so Slate can sign in for you without exposing it.</p>
        </div>
      ) : (
        <ul className="tiles">
          {logins.map(item => (
            <VaultRow
              key={item.id}
              item={item}
              offline={offline}
              removing={removingId === item.id}
              verifying={verifyingId === item.id}
              verifiedLength={verified[item.id]}
              onVerify={entry => void handleVerify(entry)}
              onRemove={entry => void handleRemove(entry)}
            />
          ))}
        </ul>
      )}

      <h2>Secrets</h2>
      {items === undefined ? (
        offline ? (
          <p className="hint">Secrets will appear once you reconnect.</p>
        ) : null
      ) : secrets.length === 0 ? (
        <div className="note">
          <p>No API keys or secrets saved yet. Add one above to store it encrypted in your cloud vault.</p>
        </div>
      ) : (
        <ul className="tiles">
          {secrets.map(item => (
            <VaultRow
              key={item.id}
              item={item}
              offline={offline}
              removing={removingId === item.id}
              verifying={verifyingId === item.id}
              verifiedLength={verified[item.id]}
              onVerify={entry => void handleVerify(entry)}
              onRemove={entry => void handleRemove(entry)}
            />
          ))}
        </ul>
      )}
    </>
  )
}
