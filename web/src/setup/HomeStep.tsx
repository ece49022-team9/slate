import { useEffect, useRef, useState } from 'react'
import { homeApi } from './homeApi.ts'
import { browserZone, localTime, locationProblem, placeLabel, samePlace, zoneCity, type Place } from './home.ts'

type Source = 'saved' | 'zone' | 'location' | 'typed'

const SEARCH_DELAY_MS = 300
const LOCATE_TIMEOUT_MS = 10_000

const sourceNote: Record<Source, string> = {
  saved: 'Saved now',
  zone: 'You picked the suggestion',
  location: 'From your location',
  typed: 'You picked this',
}

export function HomeStep({ title, intro, current, offline = false, saveLabel, onSave, onSkip, onCancel }: {
  title: string
  intro: string
  current?: Place | null
  offline?: boolean
  saveLabel: string
  onSave: (place: Place) => Promise<void>
  onSkip?: () => void
  onCancel?: () => void
}) {
  const [chosen, setChosen] = useState<Place | null>(current ?? null)
  const [source, setSource] = useState<Source>(current ? 'saved' : 'typed')
  const [suggested, setSuggested] = useState<Place | null>(null)
  const [query, setQuery] = useState('')
  const [results, setResults] = useState<Place[]>([])
  const [searching, setSearching] = useState(false)
  const [locating, setLocating] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [now, setNow] = useState(() => new Date())
  const asked = useRef(0)
  const picked = useRef(0)

  useEffect(() => {
    const timer = setInterval(() => setNow(new Date()), 30_000)
    return () => clearInterval(timer)
  }, [])

  useEffect(() => {
    if (current || offline) return
    const city = zoneCity(browserZone())
    if (!city) return
    let live = true
    homeApi.places(city)
      .then(found => { if (live) setSuggested(found.places[0] ?? null) })
      .catch(failure => console.warn('slate.home: zone suggestion failed', failure))
    return () => { live = false }
  }, [current, offline])

  const typed = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  useEffect(() => () => clearTimeout(typed.current), [])

  const type = (value: string) => {
    setQuery(value)
    clearTimeout(typed.current)
    const text = value.trim()
    const ticket = ++asked.current
    if (!text) {
      setResults([])
      setSearching(false)
      return
    }
    setSearching(true)
    typed.current = setTimeout(() => {
      homeApi.places(text)
        .then(found => {
          if (ticket !== asked.current) return
          setResults(found.places)
          setError(found.places.length ? '' : `No place called ${text}. Try adding the state or country.`)
        })
        .catch(failure => {
          if (ticket !== asked.current) return
          setResults([])
          setError((failure as Error).message)
        })
        .finally(() => { if (ticket === asked.current) setSearching(false) })
    }, SEARCH_DELAY_MS)
  }

  const locate = () => {
    setError('')
    if (!('geolocation' in navigator)) {
      setError(locationProblem(undefined))
      return
    }
    setLocating(true)
    const ticket = ++picked.current
    const fresh = () => ticket === picked.current
    navigator.geolocation.getCurrentPosition(
      position => {
        if (!fresh()) return
        homeApi.placeNear(position.coords.latitude, position.coords.longitude)
          .then(place => {
            if (!fresh()) {
              console.info('slate.home: a city was picked while locating; kept the pick')
              return
            }
            setChosen(place)
            setSource('location')
            type('')
          })
          .catch(failure => { if (fresh()) setError((failure as Error).message) })
          .finally(() => { if (fresh()) setLocating(false) })
      },
      failure => {
        console.warn('slate.home: location unavailable', failure.code, failure.message)
        if (!fresh()) return
        setLocating(false)
        setError(locationProblem(failure.code))
      },
      { enableHighAccuracy: false, timeout: LOCATE_TIMEOUT_MS, maximumAge: 600_000 },
    )
  }

  const pick = (place: Place, from: Source = 'typed') => {
    picked.current += 1
    setLocating(false)
    setChosen(place)
    setSource(from)
    type('')
    setError('')
  }

  const save = async () => {
    if (!chosen) return
    setSaving(true)
    setError('')
    try {
      await onSave(chosen)
    } catch (failure) {
      setError((failure as Error).message)
    } finally {
      setSaving(false)
    }
  }

  const unchanged = Boolean(onCancel) && samePlace(current, chosen)

  return (
    <>
      <h1>{title}</h1>
      <p className="quiet">{intro}</p>
      {chosen && (
        <div className="note home-choice" aria-live="polite">
          <p><strong>{placeLabel(chosen)}</strong></p>
          <p className="hint">{localTime(chosen.time_zone, now)} there · {chosen.time_zone.replace(/_/g, ' ')} · {sourceNote[source]}</p>
        </div>
      )}
      {!chosen && suggested && (
        <>
          <p className="hint">Suggested from this device’s time zone. Tap it if that’s right.</p>
          <ul className="tiles home-results">
            <li>
              <button type="button" className="tile" onClick={() => pick(suggested, 'zone')}>
                <span className="grow">{placeLabel(suggested)}</span>
                <span className="meta">{localTime(suggested.time_zone, now)}</span>
              </button>
            </li>
          </ul>
        </>
      )}
      <div className="actions">
        <button type="button" className={chosen ? 'pill' : 'pill solid'} disabled={offline || locating} onClick={locate}>
          {locating ? 'Finding you…' : 'Use my location'}
        </button>
      </div>
      <label htmlFor="home-city">{chosen ? 'Or type another city' : 'Or type your city'}</label>
      <input
        id="home-city"
        value={query}
        maxLength={100}
        autoComplete="address-level2"
        placeholder="West Lafayette, Indiana"
        disabled={offline}
        onChange={event => type(event.target.value)}
      />
      {searching && <p className="hint">Looking…</p>}
      {results.length > 0 && (
        <ul className="tiles home-results">
          {results.map(place => (
            <li key={`${placeLabel(place)}-${place.latitude}-${place.longitude}`}>
              <button type="button" className="tile" onClick={() => pick(place)}>
                <span className="grow">{placeLabel(place)}</span>
                <span className="meta">{localTime(place.time_zone, now)}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
      <div className="actions">
        <button type="button" className="pill solid" disabled={offline || saving || !chosen || unchanged} onClick={() => void save()}>
          {saving ? 'Saving…' : saveLabel}
        </button>
        {onCancel && <button type="button" className="pill" onClick={onCancel}>Cancel</button>}
        {onSkip && <button type="button" className="text" onClick={onSkip}>Skip for now</button>}
      </div>
      {offline && <p className="hint">Needs a connection</p>}
      {error && !offline && <p className="error" role="alert">{error}</p>}
    </>
  )
}
