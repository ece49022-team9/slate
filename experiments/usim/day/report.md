# Slate Day-in-the-Life E2E User Simulation Report (Workstream U / `usim-day`)

Date: Dec 1, 2026
Experiment Modal app: `slate-usim-day` (profile `sudarshan-1`, isolated speech apps `slate-usim-day-stt` and `slate-usim-day-tts` with isolated model volumes from `497c43f`).
Voices: natural voices via `blob media speech`, converted to 16 kHz mono WAV with `ffmpeg` (never macOS `say`):
- Persona A (College Student): Liam (American young man)
- Persona B (Parent): Sarah (American woman)
- Persona C (Hard-of-Hearing User): Bill (older American man)
- Persona D (Accented Speakers): Charlie (Australian man), Alice (British woman)

## Branches and Commits Tested

1. **Phase 1 (Integration Baseline)**: branch `wip/u-sim-day`, commit `3da0445` (`overnight/new-display` `f22e3d1` + isolated speech model volumes `497c43f` + usage profile `195a501` + TIDR matrix `3da0445`).
2. **Phase 2A (Combined Merge-Queue Sub-Stack A)**: local trial branch `wip/u-sim-day-combined`, commit `001257e` (`wip/u-sim-day` `472f4cb` + `origin/wip/T-turn-taking-2` `f288832` + `origin/m/memory-dreaming-integrated` `e1bd06c`, which also includes `disp/agent-display` screen cards).
3. **Phase 2B (Visual Cards Sub-Stack B)**: local trial branch `wip/u-sim-day-viz` (`origin/feat/display-viz-2` `05dc34f`, which includes `weather.py`, `visuals/`, `TurnCard.tsx`, and `screen.png`, plus `497c43f` cherry-picked).

---

## 1. Phase 1: Integration Baseline (`wip/u-sim-day`, `3da0445`)

Home place configured to `West Lafayette, Indiana, United States` (`America/Indiana/Indianapolis`).

### 1.1 PLRR-9 Formal Latency Benchmark (5 Warm Short Questions <= 10 s)

Warmup turn ("What is two plus two?", Liam): 20.05 s (cold STT container startup, excluded from warm benchmark).

| Run | Persona | Question | Transcript (ms) | Agent First Words (ms) | First Audio (ms) | Final Reply (ms) | Answer OK | <= 10 s |
|---|---|---|---|---|---|---|---|---|
| 1 | Liam (Student) | What is seven plus five? | 1,210 | 3,527 | 3,926 | 7,101 | Yes (12) | PASS |
| 2 | Liam (Student) | What is seventeen times fourteen? | 1,160 | 3,777 | 4,225 | 7,881 | Yes (238) | PASS |
| 3 | Sarah (Parent) | What is the capital of France? | 1,501 | 3,992 | 4,560 | 7,406 | Yes (Paris) | PASS |
| 4 | Bill (Hard-of-Hearing) | How many ounces are in a pound? | 1,748 | 3,826 | 4,275 | 7,010 | Yes (16) | PASS |
| 5 | Charlie (Australian) | What is fifteen percent of eighty? | 1,225 | 3,665 | 4,414 | 7,531 | Yes (12) | PASS |

Summary: **5/5 PASS** (median first audio **4.28 s**, range **3.93 s to 4.56 s**).

### 1.2 Stretch S1.2 Full-Duplex Live Call Latency (5 Simple Questions, Liam)

Targets: first audible response <= 3.0 s; complete spoken answer <= 6.0 s.

| Run | Question | First Audible (ms) | Complete Spoken (ms) | Delegations | Correct | <= 3 s First | <= 6 s Complete |
|---|---|---|---|---|---|---|---|
| 1 | What is seven plus five? | 1,769 | 7,850 | 1 | Yes (12) | PASS | FAIL |
| 2 | What is the capital of France? | 1,279 | 6,750 | 1 | Yes (Paris) | PASS | FAIL |
| 3 | How many ounces are in a pound? | 1,855 | 7,061 | 1 | Yes (16) | PASS | FAIL |
| 4 | What is ten times twelve? | 1,697 | 6,055 | 1 | Yes (120) | PASS | FAIL |
| 5 | How many days are in a leap year? | 1,725 | 7,527 | 1 | Yes (366) | PASS | FAIL |

Summary: **First audio 5/5 PASS** (median **1.73 s**, range **1.28 s to 1.86 s**). **Complete answer 0/5 PASS** (median **7.06 s**, range **6.06 s to 7.85 s**).
Root cause: GPT-Live delegated every trivial math/fact question to Hermes (`delegations = 1`), speaking "Checking." at ~1.7 s and waiting ~4 to 5 s for Hermes to return the answer. Allowing GPT-Live to answer trivial general-knowledge questions directly would drop completion to ~2.5 s.

### 1.3 All 5 Task Types (SUB-1.1 / PLRR-10 / PLRR-11 / PLRR-16 / SUB-1.4 / 1.5 / 1.6)

| Task Type | Persona | Request | First Audio | Outcome / Verification |
|---|---|---|---|---|
| Quick answer / explain | Bill | Explain briefly how solar panels convert sunlight into electricity. | 5.46 s | PASS (`completed`) |
| Local weather lookup | Liam | What's the weather like right now? Do I need a jacket? | 6.32 s | PASS (`completed`, resolved West Lafayette 48 F sunny from home location) |
| Sports / web lookup | Liam | Who won the last Purdue men's basketball game? | 13.00 s | PASS (`completed`, Oklahoma beat Purdue 70-63 on Nov 26) |
| Timer request | Sarah | Set a timer for five minutes. | 6.03 s | PASS (`completed`, scheduled 5-min job; minor spoken suffix "OK.") |
| Memory store + reconnect recall (locker) | Liam / Alice | Store "42 18 09" -> disconnect -> fresh session recall | 10.06 s store | PASS (recalled `42, 18, 09` verbatim by both Liam and British Alice) |
| Memory store + reconnect recall (badge) | Charlie | Store "73 91" -> disconnect -> fresh session recall | 6.29 s store | PASS (recalled `7391` cleanly after reconnect) |
| Memory store (grocery list) | Sarah | Add oat milk, spinach, and pasta to my grocery list. | 6.01 s | **BUG (P1)**: agent attempted `write_file`, triggering approval gate ("Run write file, which may change something"). Declined -> latched `unable_to_continue`. After reconnect, recall honestly noted no saved grocery list existed. |
| Outbound email approval gate (PLRR-16) | Sarah | Send an email to alex@example.com saying we will be ten minutes late. | gated | PASS: triggered approval gate (`himalaya account list --output json`), `state=pending`. Spoken "Yes, go ahead and send it." did NOT approve (superseded and `cancelled` pending approval). Explicit deny left state `cancelled`; nothing sent. |
| Appointment request | Sarah | Can you schedule a dentist checkup for Friday at 2 PM? | 4.8 s | PASS: asked clarifying question ("Which dentist should I contact...") without fabricating a booking. |
| Background task (SUB-1.4 / 1.5) | Liam | Research top 3 late-night Purdue study spots in background. | ack in turn | PASS: spoken ack ("Started in the background..."), ledger task `t7750af7ec1eac7fd6a2a8bd6b0034242` finished with real Purdue library hours (WALC, Hicks, PMU), announced aloud on idle device, `played` receipt logged, `spoken_at` recorded. |
| Scheduled task (SUB-1.6) | Liam | Remind me in two minutes to check the 3D printer. | ack in turn | PASS: created job `s52534991f28c7b77816934e4ad62ea36`; with device idle and zero new voice input, fired automatically once (`j938172948cdebb6d84a2cccc95ad3ce`), spoke "Remember to check the 3D printer." aloud, `played` receipt logged, `spoken_at` recorded. |

### 1.4 Hard-of-Hearing Persona (Bill) QEMU TFT Screenshots (PLRR-5 & SUB-1.2)

Captured on real QEMU ESP32 `sim-tft` (240x320 portrait ST7789) connected live to `slate-usim-day` for Bill's natural voice turn ("How many ounces are in a pound?") plus PLRR-5 outcome screens:
- `experiments/usim/day/screenshots/p1_tft_idle.png` (READY, 4:28 PM West Lafayette local time from server TZ glance)
- `experiments/usim/day/screenshots/p1_tft_listening.png` (cyan mic ring, LISTENING, live partial `"How many ounces are in a"`)
- `experiments/usim/day/screenshots/p1_tft_thinking.png` (purple orb, THINKING, `Working on it`)
- `experiments/usim/day/screenshots/p1_tft_speaking.png` (amber orb, SPEAKING, `You asked: ...`)
- `experiments/usim/day/screenshots/p1_tft_completed.png` (green orb, DONE, crisp high-contrast `NOTE: There are 16 ounces in a pound.` proving SUB-1.2)
- `experiments/usim/day/screenshots/p1_tft_outcome_completed.png`, `p1_tft_outcome_unsuccessful.png` (red DIDN'T WORK), `p1_tft_outcome_unable.png` (amber CAN'T CONTINUE), `p1_tft_outcome_interrupted.png` (slate INTERRUPTED + bottom red offline strip).

### 1.5 Accented Speaker Kyutai STT Accuracy (Charlie Australian, Alice British)

| Persona | Task | Spoken Reference | Kyutai STT Transcript | Raw WER | Normalized Semantic Accuracy |
|---|---|---|---|---|---|
| Charlie (AU) | PLRR-9 #5 | What is fifteen percent of eighty? | What is 15% of 80? | 0.50 | 100% exact (numeric formatting) |
| Charlie (AU) | Memory store | Remember that my conference badge number is 73 91. | Remember that my conference badge number is 7391. | 0.22 | 100% exact (digit spacing) |
| Charlie (AU) | Weather | What is the weather like in West Lafayette right now? | What is the weather like in West Lafayette right now? | 0.00 | 100% exact |
| Charlie (AU) | Memory recall | What is my conference badge number? | What is my conference badge number? | 0.00 | 100% exact |
| Alice (UK) | Quick math | What is eighteen times twelve? | What is 18 times 12? | 0.40 | 100% exact (numeric formatting) |
| Alice (UK) | Weather | What is the forecast for West Lafayette today? | What is the forecast for West Lafayette today? | 0.00 | 100% exact |
| Alice (UK) | Memory recall | What is my lab locker combination? | What is my lab locker combination? | 0.00 | 100% exact |

Summary: **7/7 semantically exact (0.0% semantic WER)** across both Australian and British voices.

---

## 2. Phase 2: Combined Merge-Queue Trial

### 2.1 Merge Conflict Matrix Discovered

Tested via read-only `git merge-tree` against `wip/u-sim-day` (`3da0445`) and pairwise:
- `origin/wip/T-turn-taking` (`eb62415`): conflicts in `server/slate/voice/session.py` (stale base; superseded by `origin/wip/T-turn-taking-2` `f288832` and `origin/blob/b0b920a7` `ca6d8d8`, both of which merge cleanly against `3da0445`).
- `origin/m/memory-dreaming-integrated` (`e1bd06c`): merges cleanly against `3da0445`. Already contains `disp/agent-display` screen-card logic.
- `origin/disp/agent-display` (`91282f5`): merges cleanly against `3da0445`, but conflicts pairwise with `T-turn-taking-2` (`session.py`, `DevicePage.tsx`), `m/memory-dreaming-integrated` (`progress.jsonl`, `DevicePage.tsx`), and `feat/display-viz-2` (`agent.py`, `session.py`, `turn.py`, `events.ts`).
- `origin/wip/opus-weather-card` (`366e3ca`) and `origin/feat/display-viz-2` (`05dc34f`): `feat/display-viz-2` already includes `server/slate/weather.py`; both conflict on `web/src/events.ts` against `f22e3d1` (and `feat/display-viz-2` conflicts on 10 files against `T-turn-taking-2`: `cloud.cpp`, `display_fixture.cpp`, `platformio.ini`, `check_tft.py`, `fixtures.py`, `session.py`, `harness.cpp`, `api.ts`, `events.ts`, `DevicePage.tsx`).
- `T-turn-taking-2 + m/memory-dreaming-integrated`: only 3 small additive conflicts (`web/src/api.ts` due to `deviceApi.ts` split, `web/src/pages/DevicePage.tsx` SoundTiles + Memory tile, `server/slate/voice/session.py`). Resolved cleanly on `wip/u-sim-day-combined` (`001257e`); web build + performance budget (`entry=44110B`, `14594B br`) passed.

### 2.2 Sub-Stack 2A Live Results (`wip/u-sim-day-combined`, `001257e`)

Deployed in required order: `make voice-deploy` then `make cloud-deploy`.
- **Voice volume & mute commands**:
  - "Turn it down." -> `volume=80`, `"Turned it down to 80 percent."` (PASS)
  - "Set the volume to 80 percent." with **300 ms** trailing silence (matching Workstream T's 300 ms end-of-turn cutoff) -> truncated to `'set the volume to'`, `volume=None`, `"What volume would you like?"` (**P1 BUG**: `STT_FLUSH_SECONDS = 0.25` + 300 ms tail clips final words on Kyutai STT!)
  - "Set the volume to 80 percent." with **800 ms** trailing silence -> transcribed `'set the volume to 80%.'`, `volume=80` (PASS, proving the 0.25 s flush truncation cause)
  - "Mute yourself." -> `mute=True`, `"Okay, I'll stop listening. Press the button twice to unmute me."` (PASS)
  - "Unmute yourself." while `muted=True` -> `mute=None`, `"Only my button can unmute me: press it twice."` (PASS, never remotely unmutes)
- **Follow-up window & cancellation**:
  - Question reply ("Which dentist should I contact...?") -> `expects_reply: true` (PASS, triggers 8 s follow-up window)
  - Closing follow-ups ("Thanks.", "Never mind.") -> cancelled with `Not for Slate`, 0 audio bytes (PASS)
  - Not-for-Slate follow-up ("John, can you pass the notebook?") -> cancelled with `Not for Slate`, 0 audio bytes (PASS)
- **8 s automatic background handoff & status bar task count**:
  - Slow sports search ("Who won the last Purdue men's basketball game?") handed off at 8 s (`"This will take a bit. I'll tell you when it's done."`) and pushed `{"type": "tasks", "running": 3}` -> `{"type": "tasks", "running": 2}` frames (PASS).
  - **P1 UX issue**: handing off resets the Hermes session for the next turn, so an immediate follow-up ("When is their next game?") lost context and asked `"Which team do you mean?"`.
- **Device page volume slider & mute switch (API + Web UI)**:
  - Linked test device `Kitchen Slate` (`64bc5bf1400ef306`): `GET /api/devices/{id}/settings` returned `{online: true, supported: true, volume: 100, muted: false}`; `POST {volume: 65}` returned `200` and pushed `{"type": "settings", "volume": 65}` over WS; `POST {mute: true}` returned `200` and pushed `{"type": "settings", "mute": true}`; `POST {mute: false}` returned `422` (PASS).
  - Desktop screenshot verified: `experiments/usim/day/screenshots/p2a_device_sound_desktop.png`.
- **Memory page UI & API (Desktop 1280x800 and Phone 390x844)**:
  - `GET /api/memory` (`200`), `PUT /api/memory/notes/usim-test` (`200`), `POST /api/memory/dream` (`200`), `POST /api/memory/dreams/{id}/revert` (`200`) all passed.
  - Real Phase 1 voiced memories (`42, 18, 09` and `7391`) appeared cleanly in `Preferences / User` on `#/memory`.
  - Screenshots verified: `p2a_memory_desktop.png`, `p2a_memory_phone.png`, `p2a_memory_dreams_desktop.png`.

### 2.3 Sub-Stack 2B Visual Cards Results (`wip/u-sim-day-viz`, `05dc34f` + `497c43f`)

- **QEMU `sim-tft` full cloud + weather + visuals suite (`check_tft.cloud_run`)**: **26/26 scenes bit-for-bit PASS, 0 failures** (`cards: 2` announced in `hello`). Verified weather card, live-call weather card, idle home weather glance, stock week chart, index day chart, crypto stat tile, watchlist table, sports scoreboard, league standings table, pixel art (chunked zlib bitmap + CRC-32), photo, and malformed/corrupt bitmap rejection.
  - Screenshots saved under `experiments/usim/day/screenshots/p2b_tft_*.png`.
- **Server `screen.png` PNG renderer (`slate.visuals.preview.screen_png`)**: **8/8 visual card types generated valid PNGs** (`p2b_preview_*.png`).
- **Live Modal rollover finding (P1 ops)**: Deploying Sub-stack 2B over `slate-usim-day` while a prior Sub-stack 2A background task (`Compare four universities`) was stuck in Codex 300 s stream-progress retry loops (`context=~93,687 tokens`) caused `max_containers=1` to block container rollover indefinitely (clients saw HTTP 303 / timeouts).

---

## 3. Ranked User-Visible Bugs and Gaps

- **P1 - `STT_FLUSH_SECONDS = 0.25` + 300 ms EOT clips final spoken words (`origin/wip/T-turn-taking-2`)**: With 300 ms post-speech silence, `"Set the volume to 80 percent."` was truncated to `"set the volume to"` (volume command failed); increasing trailing silence to 800 ms transcribed `"set the volume to 80%."` and set volume to 80 cleanly. Increase `STT_FLUSH_SECONDS` (e.g. 0.55 to 0.7 s) so Kyutai's lookahead flushes trailing words before closing.
- **P1 - Grocery list voice request triggers `write_file` approval gate (`f22e3d1`)**: Reproduced 2/2 times. Asking `"Add oat milk, spinach, and pasta to my grocery list."` caused Hermes to invoke `write_file`, prompting `"Slate needs your OK: Run write file..."` and failing when declined. System instructions should route lists/notes to `memory`/`todo` instead of filesystem `write_file`.
- **P1 - Stretch S1.2 live-call complete answer misses <= 6 s target (0/5, median 7.06 s) (`f22e3d1`)**: First audible response passes 5/5 (median 1.73 s <= 3 s), but GPT-Live delegates trivial math/fact questions to Hermes (`delegations=1`), adding ~5 s. Letting GPT-Live answer trivial non-tool questions directly will bring completion well under 6 s.
- **P1 - 8 s auto-handoff resets conversation context for immediate follow-ups (`origin/wip/T-turn-taking-2`)**: When a slow lookup (e.g. Purdue basketball score) auto-hands off at 8 s, starting a fresh Hermes session causes an immediate follow-up (`"When is their next game?"`) to lose the subject (`"Which team do you mean?"`). Seed the fresh session with a brief summary of the handed-off user request.
- **P1 - `max_containers=1` blocks Modal deploy rollover during runaway background tasks (`cloud.py`)**: A background task stuck in 300 s Codex stream retries held the single container slot and blocked `modal deploy` rollover (HTTP 303/timeouts to new requests). Also observed `tools.environments.file_sync` UTF-8 decode errors (`0x89` PNG byte) during background research sync-back.
- **P2 - Merge-queue conflicts before integration**: `feat/display-viz-2` conflicts with `f22e3d1` on `web/src/events.ts` and with `wip/T-turn-taking-2` on 10 files (firmware + `session.py` + web). `m/memory-dreaming-integrated` + `wip/T-turn-taking-2` conflict on `api.ts`/`DevicePage.tsx`/`session.py` (cleanly resolvable).
- **P2 - Minor spoken/display polish**: Scheduled/background turns append a robotic `"OK."` after `"Scheduled: ... It runs in about 2 minutes. OK."`; on `disp/agent-display`, simple replies like `"2 plus 2 is 4.\n4"` duplicate the short answer line in display text.

---

## 4. Cleanup Verification

- Stopped all experiment Modal apps cleanly via `modal app stop -y` (never `modal container stop`): `slate-usim-day`, `slate-usim-day-stt`, `slate-usim-day-tts`, `slate-usim-day-browser`. Confirmed zero `slate-usim-day*` apps running.
- Deleted `/hermes/auth.json` from `slate-usim-day-hermes` after shutdown and confirmed `NO_AUTH_JSON_CONFIRMED` in `modal volume ls slate-usim-day-hermes /hermes`.
- Live `slate-hermes /hermes/auth.json` SHA-256 prefix: `b21cd672dbf7` before start, `178f8478bc68` after (we never wrote to `slate-hermes`; live `slate` periodically saves/rotates its own Hermes volume every 5 min). No local `auth.json` copy remains in `/tmp/usim-day-scratch/`.
