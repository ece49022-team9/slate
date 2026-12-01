import { Stage } from '../ui/Orb.tsx'

export function SignIn({ error }: { error: string }) {
  return (
    <>
      <Stage tone="offline" word="SIGNED OUT" motion="still" />
      <h1>Open your setup link</h1>
      <p>This page signs in once, with the setup link your Slate service gives you. Open that link on this computer or phone and you stay signed in here.</p>
      {error && <p className="error" role="alert">{error}</p>}
    </>
  )
}
