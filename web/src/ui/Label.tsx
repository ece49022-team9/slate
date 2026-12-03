import type { ReactNode } from 'react'

export type Tone = 'idle' | 'working' | 'good' | 'bad' | 'off'

export function Label({ tone, children }: { tone: Tone; children: ReactNode }) {
  return (
    <p className="mono status" role="status" aria-live="polite" style={{ marginBottom: '1.5rem' }}>
      <span aria-hidden="true" className={`dot ${tone === 'idle' ? '' : tone}`} />
      <span>{children}</span>
    </p>
  )
}
