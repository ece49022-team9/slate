import { Label } from '../ui/Label.tsx'

export function SignIn({ error }: { error: string }) {
  return (
    <>
      <Label tone="off">Signed out</Label>
      <h1>Open your setup link</h1>
      <p className="quiet">Your Slate service gives you a link that signs this browser in. Open it here once and you stay signed in.</p>
      {error && <p className="error" role="alert">{error}</p>}
    </>
  )
}
