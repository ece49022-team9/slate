# Slate Fault Injection, Resilience, Security, and Web/PWA Audit Report

Run date: Dec 1, 2026
Worktree branch: `wip/u-sim-faults` (integration baseline `overnight/new-display` `f22e3d1` plus isolated experiment speech model volumes `497c43f`)
Experiment Modal app: `slate-usim-faults` (stopped and cleaned up after run)
Comparison branches verified:
- `origin/lat/link-keepalive` (`af00b04`)
- `fix/multi-device-sessions` (`e0632b9`)
- `origin/fix/socket-refusal-4401` (`f955a68`)

## 1. Scenario Pass/Fail Matrix

| Scenario | Requirements | Branch / Commit | Result | Key Evidence |
|---|---|---|---|---|
| 1. Wi-Fi unavailable and mid-turn drop | PLRR-5, PLRR-7, SUB-2.2, SUB-2.3 | `f22e3d1` | **PASS** | `make sim-tft-check` 0 failures (28/28 pixel-exact dumps), 18/18 TFT unit tests, live QEMU idle offline strip and clear, mid-listening and mid-speaking drops latch `Interrupted`, late `outcome: completed` ignored, subsequent live turn on `slate-usim-faults` answered `"Seven plus five is twelve."` (`completed`). |
| 2. Server restart mid-task and unspoken replay | PLRR-11, SUB-1.4, SUB-1.5 | `f22e3d1` | **PASS** | Real Modal Dict two-boot restart: non-read-only task marked `interrupted` (`exec_count=1`, never double-executed), read-only task recovered (`exec_count=2`). Live `slate-usim-faults` background task survived `make cloud-deploy` (7.93 s), replayed with `replay: true` and new `delivery_id` (`dt656e341...-2`), 0 repeats after `played`. QEMU firmware deduplicated repeat `dup-test-1` (7,920 audible samples first play, 0 samples on repeat). |
| 3. Slow tools and silence / keepalive watchdog | PLRR-7, SUB-2.3 | `f22e3d1` vs `origin/lat/link-keepalive@af00b04` | **FAIL on `f22e3d1` / PASS on `lat/link-keepalive`** | Live weather lookup on `slate-usim-faults` succeeded (18.02 s first audio, 33.45 s total, per-turn keepalive at 26.23 s). However, `f22e3d1` emitted 0 turnless keepalives in 12 s when `hello` announced `keepalive: true`, leaving idle frozen sockets hung. `origin/lat/link-keepalive` passed 49/49 tests (`test_link_silence`, `test_voice_session`). |
| 4. Wrong / stale / late approval (`approval_moot`) and barge-in | PLRR-6, PLRR-16 | `f22e3d1` | **PASS** | Live `slate-usim-faults` rejected wrong `run_id` (409 moot), wrong `request_id` (409 moot), broad `always`/`session` (422 / WS error), and spoken `"Yes, go ahead and approve that."` (zero execution). Late answer while idle sent `approval_moot` and spoke `"That answer came too late ... nothing was done."` (265,920 PCM bytes). QEMU barge-in stopped speaking immediately (`cancel` sent) and aborted announcement without sending `played` so the replay succeeded once idle. |
| 5. Two Slates on one account | PLRR-7, PLRR-11 | `f22e3d1` vs `fix/multi-device-sessions@e0632b9` | **FAIL on `f22e3d1` / PASS on `fix/multi-device-sessions`** | Live on `slate-usim-faults`: `Slate Beta` connecting kicked `Slate Alpha` immediately (`close 1000`, `online: false`). `fix/multi-device-sessions` passed 89/89 multi-device simulation, routing, and concurrency tests (`test_multi_device`, `test_tasks`, `test_access`). |
| 6. Hard reboot mid-task | PLRR-5, PLRR-11, SUB-1.5, SUB-2.3 | `f22e3d1` | **PASS** | Hard-killed QEMU #1 mid-listening turn; QEMU #2 booted from persisted NVS with zero re-provisioning, never claimed the aborted turn succeeded, and played and acknowledged the replayed background announcement (`dreboot-1`) once idle. |
| 7. Security and protocol boundary | PLRR-6, PLRR-12, PLRR-13, PLRR-14, S2 | `f22e3d1` vs `origin/fix/socket-refusal-4401@f955a68` | **PARTIAL on `f22e3d1` / PASS on `fix/socket-refusal-4401`** | PLRR-14: 100/100 shared vector unit tests and 20/20 live QEMU boundary fuzz checks passed with exact `turn_expired` / `invalid_params` / `unsupported` receipts. S2/PLRR-6: 0 binary mic frames sent while idle, while muted under remote adversarial frames, or while muted during a live call. PLRR-13 HTTP: 6/6 unauthorized calls returned 401. PLRR-13 WS on `f22e3d1`: missing/forged token returned HTTP 500 via Modal proxy and revoked 4401 / bad-hello 4400 were stripped to close 1000; `origin/fix/socket-refusal-4401` passed 70/70 relay and close-code tests. |
| 8. Web App and Phone PWA stress audit | PLRR-16, UX | `f22e3d1` | **PARTIAL (2 P1, 2 P2 defects)** | Zero horizontal overflow and zero JS/console errors across all 27 desktop (1280x800) and phone (390x844) route and error checks. Offline reload with cached devices, API unreachable recovery, slow-3G loading, and `/api/events` WebSocket drop/reconnect all passed. Found 2 P1 and 2 P2 defects detailed below. |

## 2. Ranked User-Visible Bugs and Gaps

### P0 (Must merge existing fix branches before demo)

1. **BUG-01 (P0): Two Slates on one account kick each other offline in a disconnect storm (`f22e3d1`)**
   - **Root cause**: `server/slate/voice/session.py:1213-1231` stores a single `VoiceSessions.current` for the entire account. Connecting a second linked Slate closes the first socket with code `4000 "Replaced by a new connection"`.
   - **Repro**: Register two devices via `POST /api/devices`, connect both WebSockets to `/api/device/socket` with their own tokens. `Slate Alpha` is dropped immediately and flips to `online: false`.
   - **Fix status**: Resolved on `fix/multi-device-sessions` (`e0632b9`, 89/89 tests passing).

2. **BUG-02 (P0): Unauthorized device WebSockets return HTTP 500 through Modal and custom close codes 4401/4400 are stripped to 1000 (`f22e3d1`)**
   - **Root cause**: `server/slate/voice/routes.py:100-103` calls `await socket.close(4401)` before `await socket.accept()`, causing Modal's default ASGI WebSocket proxy to raise `WSServerHandshakeError: 403` and return HTTP 500. Modal's default relay also rewrites accepted close codes `4401` (revoked) and `4400` (bad hello) to `1000`, breaking device close-code handling.
   - **Repro**: Connect to `wss://<app>/api/device/socket` with no `Authorization` header, a forged token, a revoked token, or a non-`hello` first frame.
   - **Fix status**: Resolved on `origin/fix/socket-refusal-4401` (`f955a68`, 70/70 tests passing).

3. **BUG-03 (P0): Idle cloud socket has no keepalive watchdog; a frozen backend leaves Slate stuck "online" forever (`f22e3d1`)**
   - **Root cause**: `server/slate/voice/session.py:56` only sends per-turn keepalives every 30 s, and `firmware/main/cloud.cpp:173` only checks a 120 s silence timer during an active turn. When Modal preempts or stalls a container while idle, Modal's proxy keeps answering WebSocket pings so the board never reconnects.
   - **Repro**: Connect with `hello` carrying `"keepalive": true` on `f22e3d1`; observe 0 keepalive frames over 12 s.
   - **Fix status**: Resolved on `origin/lat/link-keepalive` (`af00b04`, 49/49 tests passing).

### P1 (Unfixed user-visible gaps on `f22e3d1`)

4. **BUG-04 (P1): No pending approval banner or approve/decline controls on the Web/PWA Device page or Home page**
   - **Root cause**: `web/src/pages/DevicePage.tsx:103-137` and `web/src/pages/Home.tsx` do not fetch or subscribe to pending approvals and render no approve/decline controls. Approval UI exists only in the USB developer bench (`web/src/pages/Bench.tsx:769-773`) and in browser-mic voice (`web/src/voice.ts:228`).
   - **Repro**: Open `#/` or `#/device/:id` on desktop or phone while a Slate has a pending approval; no approval banner or buttons appear.
   - **Impact**: A user on their phone PWA cannot approve or decline a pending action (such as an email send or purchase) when not holding the physical board.
   - **Screenshot**: `experiments/usim/faults/screenshots/web_desktop_device_page.png`, `experiments/usim/faults/screenshots/web_phone_device_page.png`.

5. **BUG-05 (P1): HTTP 500 on `GET /api/devices/:id` falsely displays `"This Slate isn't on your account"`**
   - **Root cause**: `web/src/pages/DevicePage.tsx:57-61` checks `if (!device) { if (error) return <><h1>This Slate isn't on your account</h1><p className="error" role="alert">{error}</p></> }` without distinguishing `ApiError.status === 404` from `5xx` server errors.
   - **Repro**: Navigate to `#/device/:id` when the server returns HTTP 500 with `{"detail": "Internal Server Error"}`. The page displays the heading `"This Slate isn't on your account"` above `"Internal Server Error"`.
   - **Screenshot**: `experiments/usim/faults/screenshots/web_desktop_device_http_500.png`.

### P2 (Polish and accuracy issues)

6. **BUG-06 (P2): Device `last_seen_at` is never updated on disconnect, causing misleading `"Offline, seen N min/h ago"` immediately after drop**
   - **Root cause**: `server/slate/voice/routes.py:117` calls `devices.seen(found.device_id)` only on connect, never on disconnect. `web/src/pages/DevicePage.tsx:35-38` only updates `last_seen_at: Date.now() / 1000` when `event.online` is `true`. When a device that was connected for 5 hours drops Wi-Fi, the UI immediately reads `"Offline, seen 5 h ago"` instead of `"Offline, seen just now"`.
   - **Repro**: Connect a Slate for >30 s, then disconnect its WebSocket while watching `#/device/:id`. Status flips directly from `"Online"` to `"Offline, seen 1 min ago"` within 2 seconds.
   - **Evidence**: `experiments/usim/faults/logs/web_pwa_audit.json` (`events_after_device_offline`).

7. **BUG-07 (P2): Inconsistent offline disabled-action copy on `DevicePage`**
   - **Root cause**: `web/src/pages/DevicePage.tsx:120` renders `"Needs internet"` on the `"Set where Slate lives"` tile while lines 122-123 render `"Needs a connection"` on `"Rename"` and `"Remove from your account"`.
   - **Repro**: Toggle browser offline while viewing `#/device/:id`.
   - **Screenshot**: `experiments/usim/faults/screenshots/web_phone_offline_device_page.png`.

8. **Observation (UX alignment note)**: On `f22e3d1`, the muted TFT screen (`experiments/usim/faults/screenshots/tft_s7_live_call_muted.png`) reads `"Press the button to turn it on"`, which will need to stay aligned with Turn-Taking v3's `"Double press to unmute"` copy when `origin/wip/T-turn-taking` merges. Also, during the 33.45 s live weather lookup on `slate-usim-faults`, no spoken preamble fired before the 18.02 s first audio because no `tool` progress frame preceded the final reply.

## 3. Captured Evidence and Artifacts

- Machine-readable results: `experiments/usim/faults/results.json`
- Raw probe logs:
  - `experiments/usim/faults/logs/cloud_faults.json`
  - `experiments/usim/faults/logs/restart_replay.json`
  - `experiments/usim/faults/logs/qemu_faults.json`
  - `experiments/usim/faults/logs/dedup_and_events.json`
  - `experiments/usim/faults/logs/web_pwa_audit.json`
  - `experiments/usim/faults/logs/sim_tft_check.log`
  - `experiments/usim/faults/logs/cmp_keepalive.log`, `cmp_multidev.log`, `cmp_refusal4401.log`
- Key TFT screenshots (`experiments/usim/faults/screenshots/`):
  - `tft_s1_idle_online.png`, `tft_s1_idle_offline.png`, `tft_s1_idle_reconnected.png`
  - `tft_s1_mid_listen_interrupted.png`, `tft_s1_mid_speak_interrupted.png`, `tft_s1_late_outcome_ignored.png`, `tft_s1_recovery_completed.png`
  - `tft_s4_barge_in_stopped.png`, `tft_s4_announcement_barge_in.png`
  - `tft_s6_before_hard_reboot.png`, `tft_s6_after_reboot_idle.png`, `tft_s6_reboot_announcement.png`
  - `tft_s7_muted.png`, `tft_s7_live_call_muted.png`
- Key Web/PWA screenshots (`experiments/usim/faults/screenshots/`):
  - `web_desktop_device_http_500.png` (BUG-05)
  - `web_desktop_device_page.png`, `web_phone_device_page.png` (BUG-04)
  - `web_phone_offline_device_page.png` (BUG-07 + verified offline mode)
  - `web_phone_offline_home_after_reload.png`, `web_desktop_api_unreachable.png`, `web_desktop_invalid_invite.png`, `web_phone_dev_bench.png`

## 4. Cleanup Verification

- Stopped Modal apps: `slate-usim-faults`, `slate-usim-faults-stt`, `slate-usim-faults-tts`, `slate-usim-faults-browser` (`modal app list` shows zero running `slate-usim-faults*` apps).
- Removed `/hermes/auth.json` from `slate-usim-faults-hermes` after stopping the app and verified it is absent.
- Deleted temporary Modal Dict `slate-usim-faults-restart-be810690`.
- Verified live `slate-hermes` `/hermes/auth.json` SHA-256 prefix remained unchanged (`b21cd672dbf76c0f` before and after).
- Removed all local scratch copies of `auth.json` from `/tmp/usim-faults-scratch/`.
