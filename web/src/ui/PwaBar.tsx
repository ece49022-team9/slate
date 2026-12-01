import { useState } from 'react'
import { pwa, type PwaState } from '../pwa.ts'

export function StatusBanners({ state, onRetry, hideOffline = false }: { state: PwaState; onRetry: () => void; hideOffline?: boolean }) {
  const offline = !hideOffline && (!state.online || !state.reachable)
  return (
    <>
      {offline && (
        <div className="banner" role="status" aria-live="polite">
          <span className="status mono">
            <span aria-hidden="true" className="dot off" />
            <span>{!state.online ? 'Offline' : 'Reconnecting'}</span>
          </span>
          <p>{!state.online ? 'No internet connection. Live device status and changes resume when you are back online.' : 'Cannot reach your Slate service right now. Check your connection and try again.'}</p>
          <button type="button" className="pill" onClick={onRetry}>Retry</button>
        </div>
      )}
      {state.updateReady && (
        <div className="banner" role="status" aria-live="polite">
          <span className="status mono">
            <span aria-hidden="true" className="dot working" />
            <span>Update ready</span>
          </span>
          <p>A newer version of Slate is ready. Reload to switch to it.</p>
          <button type="button" className="pill solid" onClick={() => pwa.applyUpdate()}>Reload</button>
        </div>
      )}
    </>
  )
}

export function InstallPrompt({ state }: { state: PwaState }) {
  const [showIos, setShowIos] = useState(false)
  if (state.standalone || state.installDismissed) return null
  if (!state.canInstall && !state.iosInstallHint) return null

  return (
    <section className="install-card" aria-label="Install Slate app">
      <div className="install-head">
        <div>
          <p className="mono status" style={{ marginBottom: '0.4rem' }}>
            <span aria-hidden="true" className="dot" />
            <span>Install app</span>
          </p>
          <p className="quiet" style={{ fontSize: 16, lineHeight: '22px', marginBottom: 0 }}>
            Add Slate to your home screen for full-screen setup and quick access.
          </p>
        </div>
      </div>
      {state.canInstall && (
        <div className="actions" style={{ marginTop: '1rem' }}>
          <button type="button" className="pill solid" onClick={() => void pwa.promptInstall()}>Install Slate</button>
          <button type="button" className="text" onClick={() => pwa.dismissInstall()}>Not now</button>
        </div>
      )}
      {!state.canInstall && state.iosInstallHint && (
        <>
          <div className="actions" style={{ marginTop: '1rem' }}>
            <button type="button" className="pill" aria-expanded={showIos} onClick={() => setShowIos(!showIos)}>
              {showIos ? 'Hide steps' : 'Add to Home Screen'}
            </button>
            <button type="button" className="text" onClick={() => pwa.dismissInstall()}>Not now</button>
          </div>
          {showIos && (
            <ol className="howto" style={{ marginTop: '1rem' }}>
              <li>Tap <strong>Share</strong> in Safari’s toolbar (or open the <strong>Page Menu</strong>, then <strong>Share</strong>).</li>
              <li>Tap <strong>Add to Home Screen</strong>.</li>
              <li>Tap <strong>Add</strong>, then open Slate from your Home Screen.</li>
            </ol>
          )}
        </>
      )}
    </section>
  )
}
