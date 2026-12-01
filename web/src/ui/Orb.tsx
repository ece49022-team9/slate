import type { CSSProperties } from 'react'

export type Tone = 'idle' | 'listening' | 'thinking' | 'speaking' | 'done' | 'failed' | 'warning' | 'offline'

export function Orb({ tone, size = 44, motion = 'breathing' }: { tone: Tone; size?: number; motion?: 'breathing' | 'busy' | 'still' }) {
  const style = { '--tone': `var(--${tone})`, '--size': `${size}px`, width: size, height: size } as CSSProperties
  return <span aria-hidden="true" className={`orb ${motion === 'still' ? '' : motion}`} style={style} />
}

export function Stage({ tone, word, motion }: { tone: Tone; word: string; motion?: 'breathing' | 'busy' | 'still' }) {
  return (
    <div className="stage">
      <Orb tone={tone} motion={motion} />
      <span className="word" style={{ color: `var(--${tone})` }}>{word}</span>
    </div>
  )
}
