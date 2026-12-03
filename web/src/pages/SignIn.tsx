import { useState, type FormEvent } from 'react'
import { NetworkError, signIn, signInPassword } from '../api.ts'
import { extractInvite } from '../pwa.ts'
import { Label } from '../ui/Label.tsx'

export function SignIn({ error, offline, waiting, onSignedIn }: { error: string; offline: boolean; waiting: boolean; onSignedIn: () => void }) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [linkText, setLinkText] = useState('')
  const [busy, setBusy] = useState<'password' | 'invite' | null>(null)
  const [localError, setLocalError] = useState('')

  const submitPassword = async (event: FormEvent) => {
    event.preventDefault()
    const trimmed = username.trim()
    if (!trimmed || !password) return
    setBusy('password')
    setLocalError('')
    try {
      await signInPassword(trimmed, password)
      setPassword('')
      onSignedIn()
    } catch (failure) {
      setLocalError(
        failure instanceof NetworkError
          ? 'Could not reach your Slate service. Check your connection and try again.'
          : (failure as Error).message,
      )
    } finally {
      setBusy(null)
    }
  }

  const submitInvite = async (event: FormEvent) => {
    event.preventDefault()
    const invite = extractInvite(linkText)
    if (!invite) return
    setBusy('invite')
    setLocalError('')
    try {
      await signIn(invite)
      setLinkText('')
      onSignedIn()
    } catch (failure) {
      if (failure instanceof NetworkError) {
        history.replaceState(null, '', `${location.pathname}${location.search}#invite=${encodeURIComponent(invite)}`)
        setLinkText('')
        onSignedIn()
        return
      }
      setLocalError((failure as Error).message)
    } finally {
      setBusy(null)
    }
  }

  if (waiting) {
    return (
      <>
        <Label tone="working">Setup link saved</Label>
        <h1>Signing you in</h1>
        <p className="quiet">Slate signs this browser in with your setup link as soon as the connection returns. Keep this page open.</p>
      </>
    )
  }

  const isBusy = busy !== null

  return (
    <>
      <Label tone="off">{offline ? 'Sign in' : 'Signed out'}</Label>
      <h1>Sign in</h1>
      <p className="quiet">Sign in with your account to access your Slate devices, tasks, and memory.</p>
      <form onSubmit={event => void submitPassword(event)} style={{ marginTop: '1.5rem' }}>
        <label htmlFor="login-username">Username or email</label>
        <input
          id="login-username"
          type="text"
          value={username}
          placeholder="you@example.com"
          autoComplete="username"
          autoCapitalize="none"
          spellCheck={false}
          disabled={offline || isBusy}
          onChange={event => setUsername(event.target.value)}
        />
        <label htmlFor="login-password">Password</label>
        <div className="field">
          <input
            id="login-password"
            type={showPassword ? 'text' : 'password'}
            value={password}
            autoComplete="current-password"
            disabled={offline || isBusy}
            onChange={event => setPassword(event.target.value)}
          />
          <button
            type="button"
            disabled={offline || isBusy}
            onClick={() => setShowPassword(value => !value)}
          >
            {showPassword ? 'Hide' : 'Show'}
          </button>
        </div>
        <div className="actions">
          <button type="submit" className="pill solid" disabled={offline || isBusy || !username.trim() || !password}>
            {busy === 'password' ? 'Signing in...' : 'Sign in'}
          </button>
        </div>
      </form>
      {(localError || error) && <p className="error" role="alert">{localError || error}</p>}

      <h2>Or use a setup link</h2>
      <p className="quiet">Paste a one-time setup link from your Slate service to sign this browser in.</p>
      <form onSubmit={event => void submitInvite(event)}>
        <label htmlFor="setup-link">Setup link</label>
        <input
          id="setup-link"
          type="text"
          value={linkText}
          placeholder="https://.../#invite=..."
          autoComplete="off"
          spellCheck={false}
          disabled={offline || isBusy}
          onChange={event => setLinkText(event.target.value)}
        />
        <div className="actions">
          <button type="submit" className="pill" disabled={offline || isBusy || !linkText.trim()}>
            {busy === 'invite' ? 'Signing in...' : 'Use setup link'}
          </button>
        </div>
      </form>
    </>
  )
}
