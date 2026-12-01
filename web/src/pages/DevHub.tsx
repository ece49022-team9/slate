import { Label } from '../ui/Label.tsx'

export function DevHub() {
  return (
    <div className="column">
      <Label tone="idle">Developer tools</Label>
      <h1>Developer tools</h1>
      <p className="quiet">
        Direct browser tools for hardware bring-up, live TFT mirroring, and graded verification. Kept out of the first-time setup flow.
      </p>
      <ul className="tiles">
        <li>
          <a className="tile" href="#/dev/bench">
            <span aria-hidden="true" className="dot good" />
            <span className="grow">Judge bench</span>
            <span className="meta mono">Web Serial · 240x320 TFT</span>
          </a>
        </li>
      </ul>
    </div>
  )
}
