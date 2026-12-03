import { useId, type ReactElement } from 'react'
import type { TurnCard as Card } from '../api.ts'

const STYLE = `.turn-card { --sky-sun: #f59e0b; --sky-cloud: #8c96a6; --sky-rain: #2563eb; --sky-snow: #64748b; --sky-bolt: #d97706; --sky-fog: #788294; --sky-moon: #c98a00; margin: 1.5rem 0 0; padding: 20px 24px 22px; border-radius: 24px; background: var(--tile); max-width: 26rem; } @media (prefers-color-scheme: dark) { .turn-card { --sky-sun: #FFC13B; --sky-cloud: #D7DCE4; --sky-rain: #4FA3FF; --sky-snow: #E9EDF3; --sky-bolt: #FFC13B; --sky-fog: #A3ACBA; --sky-moon: #F4E3A1; } } .turn-card .card-label { margin-bottom: 0.75rem; } .turn-card.screen { padding: 12px; width: fit-content; max-width: 100%; } .turn-card.screen img { display: block; width: 240px; max-width: 100%; height: auto; aspect-ratio: 3 / 4; image-rendering: pixelated; border-radius: 14px; } .turn-card .dim { color: var(--muted); overflow-wrap: anywhere; } .turn-card .sky { flex: none; display: block; } .weather-now { display: flex; align-items: center; gap: 14px; } .weather-temp { font-size: 56px; line-height: 56px; font-weight: 500; letter-spacing: -0.04em; } .weather-range { margin-left: auto; display: grid; gap: 2px; text-align: right; font-size: 15px; } .weather-text { margin: 0.6rem 0 0; color: var(--ink-soft); overflow-wrap: anywhere; } .weather-hours { display: grid; grid-template-columns: repeat(4, 1fr); margin: 1rem 0 0; padding: 0.9rem 0 0; border-top: 1px solid var(--line); list-style: none; } .weather-hours li { display: grid; justify-items: center; gap: 4px; font-size: 15px; } .card-source { margin-top: 0.9rem; font-size: 13px; color: var(--muted); } .turn-card.list ul { margin: 0; padding: 0; list-style: none; display: grid; gap: 12px; } .turn-card.list li { display: grid; gap: 2px; padding-left: 12px; border-left: 3px solid var(--good); } .turn-card.list .title { overflow-wrap: anywhere; } .turn-card.list .lead { font-size: 13px; color: var(--good-ink); }`

if (typeof document !== 'undefined' && !document.getElementById('slate-turn-card')) {
  const style = document.createElement('style')
  style.id = 'slate-turn-card'
  style.textContent = STYLE
  document.head.append(style)
}

const SKIES = ['clear', 'partly_cloudy', 'cloudy', 'rain', 'snow', 'storm', 'fog', 'night'] as const
type Sky = (typeof SKIES)[number]

const COLORS = {
  sun: 'var(--sky-sun)',
  cloud: 'var(--sky-cloud)',
  rain: 'var(--sky-rain)',
  snow: 'var(--sky-snow)',
  bolt: 'var(--sky-bolt)',
  fog: 'var(--sky-fog)',
  moon: 'var(--sky-moon)',
}

function Sun({ cx, cy, r }: { cx: number; cy: number; r: number }) {
  const rays = Array.from({ length: 8 }, (_, i) => {
    const angle = (Math.PI * i) / 4
    const inner = r + 2.6
    const outer = r + 5.2
    return (
      <line
        key={i}
        x1={cx + inner * Math.cos(angle)}
        y1={cy + inner * Math.sin(angle)}
        x2={cx + outer * Math.cos(angle)}
        y2={cy + outer * Math.sin(angle)}
        stroke={COLORS.sun}
        strokeWidth={2}
        strokeLinecap="round"
      />
    )
  })
  return <g><circle cx={cx} cy={cy} r={r} fill={COLORS.sun} />{rays}</g>
}

function Cloud({ dx, dy, grow = 0, fill }: { dx: number; dy: number; grow?: number; fill: string }) {
  return (
    <g fill={fill}>
      <rect x={5 + dx - grow} y={16 + dy - grow} width={23 + 2 * grow} height={9 + 2 * grow} rx={4.5 + grow} />
      <circle cx={12.5 + dx} cy={17 + dy} r={6 + grow} />
      <circle cx={19.5 + dx} cy={14 + dy} r={8 + grow} />
    </g>
  )
}

function Drops({ kind }: { kind: 'rain' | 'snow' }) {
  return (
    <g>
      {[11, 17, 23].map(x => kind === 'rain'
        ? <line key={x} x1={x + 1.2} y1={24} x2={x - 1.2} y2={29.5} stroke={COLORS.rain} strokeWidth={2} strokeLinecap="round" />
        : <circle key={x} cx={x} cy={27 + (x === 17 ? 1.5 : 0)} r={1.5} fill={COLORS.snow} />)}
    </g>
  )
}

export function SkyIcon({ sky, size = 32, label }: { sky: Sky; size?: number; label?: string }) {
  const moonId = useId()
  const parts: Record<Sky, ReactElement> = {
    clear: <Sun cx={16} cy={16} r={6.5} />,
    partly_cloudy: (
      <>
        <Sun cx={11.5} cy={11.5} r={5} />
        <Cloud dx={1.5} dy={2} grow={1.6} fill="var(--tile)" />
        <Cloud dx={1.5} dy={2} fill={COLORS.cloud} />
      </>
    ),
    cloudy: <Cloud dx={-0.5} dy={0} fill={COLORS.cloud} />,
    rain: <><Cloud dx={-0.5} dy={-4} fill={COLORS.cloud} /><Drops kind="rain" /></>,
    snow: <><Cloud dx={-0.5} dy={-4} fill={COLORS.cloud} /><Drops kind="snow" /></>,
    storm: (
      <>
        <Cloud dx={-0.5} dy={-5} fill={COLORS.cloud} />
        <polygon points="18,19 13,26 16.5,26 14.5,31.5 21,23.5 17.5,23.5 19.5,19" fill={COLORS.bolt} />
      </>
    ),
    fog: (
      <g fill={COLORS.fog}>
        <rect x={6} y={9.8} width={20} height={2.4} rx={1.2} />
        <rect x={4} y={15.3} width={20} height={2.4} rx={1.2} />
        <rect x={8} y={20.8} width={20} height={2.4} rx={1.2} />
      </g>
    ),
    night: (
      <>
        <mask id={moonId}>
          <rect width={32} height={32} fill="white" />
          <circle cx={22} cy={11} r={9} fill="black" />
        </mask>
        <circle cx={17} cy={16} r={10} fill={COLORS.moon} mask={`url(#${moonId})`} />
      </>
    ),
  }
  return (
    <svg className="sky" width={size} height={size} viewBox="0 0 32 32" role={label ? 'img' : undefined} aria-label={label} aria-hidden={label ? undefined : true}>
      {parts[sky]}
    </svg>
  )
}

function isSky(value: unknown): value is Sky {
  return typeof value === 'string' && (SKIES as readonly string[]).includes(value)
}

function words(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function degrees(value: unknown): string {
  return typeof value === 'number' && Number.isFinite(value) ? `${value}°` : ''
}

function WeatherView({ data }: { data: Record<string, unknown> }) {
  if (!isSky(data.sky) || typeof data.temp !== 'number') return null
  const hours = Array.isArray(data.hours) ? data.hours.filter(hour => hour && isSky(hour.sky)) : []
  const text = words(data.text)
  return (
    <section className="turn-card weather" aria-label={`Weather in ${words(data.place)}`}>
      <div className="card-label mono">{words(data.place)}</div>
      <div className="weather-now">
        <SkyIcon sky={data.sky} size={56} label={text || data.sky} />
        <span className="weather-temp">{degrees(data.temp)}</span>
        <span className="weather-range">
          <span>H {degrees(data.high)}</span>
          <span className="dim">L {degrees(data.low)}</span>
        </span>
      </div>
      {text && <p className="weather-text">{text}</p>}
      {hours.length > 0 && (
        <ol className="weather-hours">
          {hours.slice(0, 4).map((hour, index) => (
            <li key={index}>
              <span className="dim">{words(hour.at)}</span>
              <SkyIcon sky={hour.sky} size={28} />
              <span>{degrees(hour.temp)}</span>
            </li>
          ))}
        </ol>
      )}
      {words(data.source) && <div className="card-source">From {words(data.source)}</div>}
    </section>
  )
}

function ListView({ data }: { data: Record<string, unknown> }) {
  const items = Array.isArray(data.items) ? data.items.filter(item => item && typeof item.title === 'string') : []
  if (items.length === 0) return null
  return (
    <section className="turn-card list" aria-label={words(data.label) || 'Answer'}>
      {words(data.label) && <div className="card-label mono">{words(data.label)}</div>}
      <ul>
        {items.map((item, index) => (
          <li key={index}>
            {words(item.lead) && <span className="lead">{words(item.lead)}</span>}
            <span className="title">{words(item.title)}</span>
            {words(item.sub) && <span className="dim">{words(item.sub)}</span>}
          </li>
        ))}
      </ul>
    </section>
  )
}

const DRAWN = ['chart', 'stat', 'score', 'table', 'image']

function ScreenView({ kind, src }: { kind: string; src: string }) {
  const name = kind === 'image' ? 'picture' : kind === 'score' ? 'scoreboard' : kind
  return (
    <div className="turn-card screen">
      <img src={src} width={240} height={320} alt={`The ${name} Slate drew on its screen`} />
    </div>
  )
}

export function TurnCard({ card, screen }: { card?: Card; screen?: string }) {
  if (!card || typeof card.data !== 'object' || card.data === null) return null
  if (card.kind === 'weather') return <WeatherView data={card.data} />
  if (card.kind === 'list') return <ListView data={card.data} />
  if (screen && DRAWN.includes(card.kind)) return <ScreenView kind={card.kind} src={screen} />
  return null
}
