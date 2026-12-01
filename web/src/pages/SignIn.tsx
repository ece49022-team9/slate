import { useState, type FormEvent } from 'react'
import { api } from '../api.ts'
import { extractInvite } from '../pwa.ts'
import { Label } from '../ui/Label.tsx'

export function SignIn({ error, offline, onSignedIn }: { error: string; offline: boolean; onSignedIn: () => void }) {
  const [linkText, setLinkText] = useState('')
  const [busy, setBusy] = useState(false)
  const [localError, setLocalError] = useState('')

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    const invite = extractInvite(linkText)
    if (!invite) return
    setBusy(true)
    setLocalError('')
    try {
      await api.signIn(invite)
      setLinkText('')
      onSignedIn()
    } catch (failure) {
      setLocalError(`That setup link didn’t work: ${(failure as Error).message}`)
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <Label tone="off">Signed out</Label>
      <h1>Open your setup link</h1>
      <p className="quiet">Your Slate service gives you a link that signs this browser in. Open it here once and you stay signed in.</p>
      <form onSubmit={event => void submit(event)} style={{ marginTop: '1.75rem' }}>
        <label htmlFor="setup-link">Or paste your setup link</label>
        <input
          id="setup-link"
          type="text"
          value={linkText}
          placeholder="https://…/#invite=…"
          autoComplete="off"
          spellCheck={false}
          disabled={offline || busy}
          onChange={event => setLinkText(event.target.value)}
        />
        <div className="actions">
          <button type="submit" className="pill solid" disabled={offline || busy || !linkText.trim()}>
            {busy ? 'Signing in…' : 'Sign in'}
          </button>
        </div>
      </form>
      {(localError || error) && <p className="error" role="alert">{localError || error}</p>}
    </>
  )
}
