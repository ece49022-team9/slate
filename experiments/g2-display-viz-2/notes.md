# G2 on the weather card head

- Rebased G2's 54 commits onto feat/weather-card 5c75d9c (which holds overnight/new-display 816015a). Pushed as feat/display-viz-2; feat/display-viz is left as it was.
- Conflicts kept both sides: L's place and device_id in turn scopes plus G2's screen flag; L's Places plus G2's Visuals in app lifespan; weather's lazy TurnCard chunk with Suspense plus G2's screen prop, and G2's screen styles moved into the TurnCard chunk's STYLE string.
- Semantic fixes: the visual turn tests' fake agent takes place; the eight show_* tools join READ_TOOLS so their turns keep streaming speech.
- Integration scratch: f22e3d1 (A's e5687bb and the SSE fix c6b95f7) merged with feat/display-viz-2. Only conflict was weather's web/src/events.ts import lines.
- Web main script: 44,997 B on f22e3d1 alone, 44,997 B with weather, 44,997 B with weather and G2 (budget 45,000). All G2 web code is in the DevicePage, FirstTurn and TurnCard chunks.
- make check on the integration scratch: 644 tests OK, lint, format, web build and budget OK (runs/make-check-integration-scratch.log).
- Voice turns on slate-viz-exp deployed from a tree with 4bbab9f (own slate-viz-exp-stt-models and -tts-models volumes): chart, score, table, image (album art), stat (Ethereum tile) and pixel art each drew (runs/voice-turns-per-kind.json, screens/).
- sim-tft-check run 1 (G2 plus X's 1cd4481 7f66ff3 d0ea746 7c29809 71b39e0): check_tft 318 checks ok, 0 failures; check_screenshot stopped because the visual fixtures outgrow the 767-byte serial fixture line; fixed by leaving visual scenes to the cloud pass.
