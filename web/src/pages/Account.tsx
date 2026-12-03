import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { getAccount, NetworkError, saveAccount, type AccountInfo } from '../api.ts'
import { useOfflineHint } from '../ui/hint.ts'
import { Label } from '../ui/Label.tsx'

export function Account({ offline, onSignOut }: { offline: boolean; onSignOut: () => Promise<void> }) {
  const [info, setInfo] = useState<AccountInfo | undefined>(undefined)
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [confirmPassword, setConfirmPassword] = useState('')
  const [showPasswords, setShowPasswords] = useState(false)
  const [busy, setBusy] = useState(false)
  const [signingOut, setSigningOut] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')

  const loadAccount = useCallback(async () => {
    try {
      const data = await getAccount()
      setInfo(data)
      setError('')
    } catch (failure) {
      if (failure instanceof NetworkError) return
      setError((failure as Error).message)
    }
  }, [])

  useEffect(() => {
    let active = true
    if (!offline) {
      getAccount()
        .then(data => {
          if (!active) return
          setInfo(data)
          setError('')
        })
        .catch(failure => {
          if (!active || failure instanceof NetworkError) return
          setError((failure as Error).message)
        })
    }
    return () => {
      active = false
    }
  }, [offline])

  useOfflineHint(
    offline ? 'Account settings need a connection to load or change.' : '',
  )

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    const trimmed = username.trim()
    if (!trimmed) return
    setNotice('')
    if (password.length < 8 || password.length > 128) {
      setError('Passwords must be 8 to 128 characters.')
      return
    }
    if (password !== confirmPassword) {
      setError('Passwords do not match.')
      return
    }
    setBusy(true)
    setError('')
    try {
      const saved = await saveAccount(trimmed, password)
      setPassword('')
      setConfirmPassword('')
      setUsername(saved.username)
      setNotice(`Saved password for ${saved.username}.`)
      await loadAccount()
    } catch (failure) {
      setError(
        failure instanceof NetworkError
          ? 'Could not save because the connection dropped.'
          : (failure as Error).message,
      )
    } finally {
      setBusy(false)
    }
  }

  const handleSignOut = async () => {
    setSigningOut(true)
    setError('')
    try {
      await onSignOut()
    } finally {
      setSigningOut(false)
    }
  }

  const accounts = info?.accounts ?? []

  return (
    <>
      <Label tone={offline && !info ? 'off' : 'good'}>
        {info?.username ? `Signed in as ${info.username}` : 'Signed in'}
      </Label>
      <h1>Account</h1>
      <p className="quiet">Create or update password accounts for signing in to this Slate service.</p>

      <h2>Accounts</h2>
      {info === undefined ? (
        offline ? (
          <p className="hint">Accounts will appear once you reconnect.</p>
        ) : null
      ) : accounts.length === 0 ? (
        <div className="note">
          <p>No password accounts yet. Add one below so you can sign in with a username and password.</p>
        </div>
      ) : (
        <ul className="tiles">
          {accounts.map(name => {
            const current = info.username === name
            return (
              <li key={name}>
                <button
                  type="button"
                  className="tile"
                  disabled={offline || busy}
                  onClick={() => {
                    setUsername(name)
                    setNotice('')
                    setError('')
                  }}
                >
                  <span aria-hidden="true" className={`dot ${current ? 'good' : 'off'}`} />
                  <span className="grow">{name}</span>
                  <span className="meta">{current ? 'Current' : 'Update password'}</span>
                </button>
              </li>
            )
          })}
        </ul>
      )}

      <h2>Add or update password</h2>
      <form onSubmit={event => void submit(event)}>
        <label htmlFor="account-username">Username or email</label>
        <input
          id="account-username"
          type="text"
          value={username}
          placeholder="you@example.com"
          autoComplete="username"
          autoCapitalize="none"
          spellCheck={false}
          disabled={offline || busy}
          onChange={event => setUsername(event.target.value)}
        />
        <label htmlFor="account-password">Password</label>
        <div className="field">
          <input
            id="account-password"
            type={showPasswords ? 'text' : 'password'}
            value={password}
            autoComplete="new-password"
            disabled={offline || busy}
            onChange={event => setPassword(event.target.value)}
          />
          <button
            type="button"
            disabled={offline || busy}
            onClick={() => setShowPasswords(value => !value)}
          >
            {showPasswords ? 'Hide' : 'Show'}
          </button>
        </div>
        <label htmlFor="account-confirm">Confirm password</label>
        <input
          id="account-confirm"
          type={showPasswords ? 'text' : 'password'}
          value={confirmPassword}
          autoComplete="new-password"
          disabled={offline || busy}
          onChange={event => setConfirmPassword(event.target.value)}
        />
        <p className="hint">Use 8 to 128 characters. Existing usernames have their password updated.</p>
        <div className="actions">
          <button
            type="submit"
            className="pill solid"
            disabled={offline || busy || !username.trim() || !password || !confirmPassword}
          >
            {busy ? 'Saving...' : 'Save account'}
          </button>
        </div>
      </form>

      {notice && <p className="hint" role="status">{notice}</p>}
      {error && <p className="error" role="alert">{error}</p>}

      <h2>Session</h2>
      <div className="actions" style={{ marginTop: '1rem' }}>
        <button
          type="button"
          className="pill"
          disabled={offline || signingOut}
          onClick={() => void handleSignOut()}
        >
          {signingOut ? 'Signing out...' : 'Sign out'}
        </button>
      </div>
    </>
  )
}
