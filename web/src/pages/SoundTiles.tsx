import { useEffect, useRef, useState } from 'react'
import { call, NetworkError } from '../api.ts'
import { events } from '../events.ts'

type SoundSettings = { online: boolean; supported: boolean; volume?: number | null; muted?: boolean | null }

export function SoundTiles({ id, liveOnline, offline = false, onError }: { id: string; liveOnline: boolean; offline?: boolean; onError: (message: string) => void }) {
  const [sound, setSound] = useState<SoundSettings>()
  const [volume, setVolume] = useState<number>()
  const pending = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)

  useEffect(() => {
    let live = true
    const load = () => call<SoundSettings>('GET', `/devices/${id}/settings`)
      .then(found => {
        if (!live) return
        setSound(found)
        setVolume(found.volume ?? undefined)
      })
      .catch(failure => {
        if (live && !(failure instanceof NetworkError)) console.warn('slate.settings: could not read', failure)
      })
    if (!offline) load()
    const unsubscribe = events.subscribe(event => {
      if (event.type === 'settings' && event.device_id === id) {
        setSound({ online: true, supported: true, volume: event.volume, muted: event.muted })
        setVolume(event.volume)
      } else if ((event.type === 'device' && event.device_id === id) || event.type === 'devices' || event.type === 'reconnect') {
        load()
      }
    })
    return () => { live = false; unsubscribe(); clearTimeout(pending.current) }
  }, [id, offline])

  const change = async (body: { volume?: number; mute?: true }) => {
    try {
      setSound(await call<SoundSettings>('POST', `/devices/${id}/settings`, body))
      onError('')
    } catch (failure) {
      onError((failure as Error).message)
    }
  }

  const slide = (value: number) => {
    setVolume(value)
    clearTimeout(pending.current)
    pending.current = setTimeout(() => void change({ volume: value }), 250)
  }

  if (!sound || (sound.online && !sound.supported)) return null
  const ready = liveOnline && sound.online === true
  const note = offline ? 'Needs a connection' : 'Slate is offline'

  return (
    <>
      <li>
        <label className="tile sound" htmlFor="volume">
          <span>Volume</span>
          <input
            id="volume"
            type="range"
            min={10}
            max={100}
            step={5}
            value={volume ?? 100}
            disabled={!ready}
            aria-valuetext={`${volume ?? 100} percent`}
            onChange={event => slide(Number(event.target.value))}
          />
          <span className="meta">{ready ? `${volume ?? 100}%` : note}</span>
        </label>
      </li>
      <li>
        <button
          type="button"
          className="tile"
          role="switch"
          aria-checked={sound?.muted === true}
          disabled={!ready || sound?.muted === true}
          onClick={() => void change({ mute: true })}
        >
          <span className="grow">{sound?.muted ? 'Microphone muted' : 'Mute the microphone'}</span>
          <span className="meta">{!ready ? note : sound?.muted ? 'Press Slate twice to unmute' : 'Off'}</span>
        </button>
      </li>
    </>
  )
}
