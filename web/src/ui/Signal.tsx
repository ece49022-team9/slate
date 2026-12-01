import { bars } from '../setup/protocol.ts'

export function Signal({ rssi }: { rssi: number }) {
  const level = bars(rssi)
  return (
    <span className="signal" role="img" aria-label={`Signal ${level} of 4`}>
      {[5, 8, 11, 14].map((height, index) => <i key={height} className={index < level ? 'on' : ''} style={{ height }} />)}
    </span>
  )
}

export function Lock() {
  return (
    <svg width="12" height="14" viewBox="0 0 12 14" aria-label="Needs a password" role="img">
      <rect x="1" y="6" width="10" height="7.5" rx="1.5" fill="none" stroke="currentColor" strokeWidth="1.4" />
      <path d="M3.5 6V4.2a2.5 2.5 0 0 1 5 0V6" fill="none" stroke="currentColor" strokeWidth="1.4" />
    </svg>
  )
}
