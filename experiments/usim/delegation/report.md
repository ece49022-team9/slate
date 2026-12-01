# Slate E2E User Simulation: Subagent Spawning, Delegation, and Intermediate Updates (`usim-delegation`)

Baseline tested: `overnight/new-display` commit `f22e3d1` plus isolated speech model volumes `497c43f`, deployed as isolated experiment app `slate-usim-delegation` on Modal (`MODAL_PROFILE=sudarshan-1`).
Voices: natural `blob media speech` clips with Liam and Sarah.
Additional branches audited: `origin/blob/b0b920a7` for workstream T turn-taking, 8 s automatic background handoff, `tasks` count dot, and `device_state` resting-gated delivery.

## Executive Summary

Slate's durable background task ledger and reconnect replay work reliably at the transport layer, and the agent reports partial results and fetch errors honestly when prompted. Against the Blob iMessage bar, however, Slate **fails** on parallel subagent delegation, mid-task status visibility, and silence-free intermediate updates:

1. **Zero subagent parallelism**: `"delegation"` is omitted from `TOOLSETS` in `server/slate/agent/runtime.py:24-37`, `server/slate/agent/guard.py:35-55` blocks `delegate_task` for approval and auto-denies it inside read-only tasks, and `server/slate/voice/session.py:61-86` omits `delegate_task` from `READ_TOOLS`. Multi-part requests run serially in one worker and took **751 s (12.5 min)** for S1, **134 s** for S2, and **421 s (399,934 tokens)** for S5.
2. **Hermes `api_server` async-delegation trap**: Even after enabling `"delegation"`, `gateway/platforms/api_server_runs.py:712` sets `session_history_delivery = True` for `/v1/runs` with a `session_id`. Top-level `delegate_task` calls always default to `background=True` in `tools/delegate_tool.py:720-726` and detach with no model wake in `tools/delegate_tool_dispatch.py:265-270`. Inside a Slate background worker, that would finish the run immediately with `"status": "dispatched"` and orphan every subagent result unless Slate forces synchronous fan-out in workers.
3. **Blind mid-task status ("how is that going?")**: `server/slate/agent/device_mcp.py` exposes no `list_tasks` or `check_tasks` tool, and `GET /api/tasks` at `server/slate/tasks/routes.py:145-148` requires a device token rather than a turn scope. Asking "Hey Slate, how is that going?" while S1 ran caused Hermes to grope through `session_search` and `mcp__slate_device__list_resources` and admit it could not see live progress. From a fresh session while S5 ran, it called `session_search` three times over **14.5 s of silence** and guessed from the old prompt without checking the ledger.
4. **Silence over 8 s and zero intermediate screen progress**: 4 of 7 warm turns exceeded 8 s of silence before first audio: S2 at **10.37 s**, S3 at **8.76 s**, S4c at **14.50 s**, and S5 at **8.43 s**. Zero spoken preambles, zero `task` cards, zero `tasks` count frames, and zero intermediate progress updates appeared during 134 s to 751 s runs.
5. **Subtle workstream T interaction bug**: On `origin/blob/b0b920a7`, `say_preamble` routes through `utter()`, which sets `spoke = True`. In `wait_or_hand_off`, `if spoke or run.done(): return False` then disables the 8 s automatic background handoff whenever the agent speaks a preamble before a long tool call. Additionally, T's `compose.py:227-235` `task_card` never populates `steps` even though `cards.py:129-135` and TFT firmware already render up to 3 steps.

## 6-Scenario Live Simulation Results

Warmup baseline: `s6_quick_warm.wav` ("What is seven plus five?", Liam) transcribed accurately and replied `"Seven plus five is twelve."` in 32.78 s on first-ever cold start of the isolated `slate-usim-delegation-stt` volume.

| Scenario | Voice | Status | First Audio | Max Silence | Background Duration | Tools / Delegation | Key Observation |
|---|---|---|---|---|---|---|---|
| **S1**: Research 3 ANC headphones under $350 | Liam | **FAIL** | 7.13 s | 7.13 s | **751.3 s** (12.5 min) | `start_background_task`, no `delegate_task` | Ran >50 sequential browser calls across Bose, Bing, Google, RTINGS, Tom's Guide, XDA. Summary clipped mid-sentence at 597/600 chars. Idle socket dropped silently before finish; caught up on reconnect (`replay=False`, 54.97 s audio, `played` sent). |
| **S2**: Weekend trip West Lafayette to Chicago | Sarah | **PARTIAL FAIL** | **10.37 s** | **10.37 s** | **134.0 s** (2.2 min) | `start_background_task`, no `delegate_task` | Exceeded 8 s and 10 s silence before acceptance ack. Honest about unconfirmed fares and seat availability, but ran serially with zero intermediate progress updates. |
| **S3**: Check 3 sites including 1 invalid domain | Liam | **PARTIAL** | **8.76 s** | **8.76 s** | Inline (38.67 s total) | 0 `tool` frames sent to device, no `delegate_task` | Loaded `example.com` and `python.org` accurately and honestly reported `502 Bad Gateway` for `nonexistent-slate-helper-check.invalid` without fabricating content. Silence >8 s, zero preambles, and latched `outcome=completed` despite 1 of 3 sites failing. |
| **S4**: Mid-task status check ("how is that going?" / "what tasks are running?") | Liam, Sarah | **FAIL** | 5.82 s / 4.93 s / **14.50 s** | **14.50 s** | While S1 and S5 ran | `session_search`, `list_resources` | S4a admitted `"I can't see its live progress"`. S4b admitted `"I can't verify whether it's still running or has finished"`. Fresh-session S4c burned 14.5 s on 3 `session_search` calls and guessed from the old prompt. |
| **S5**: Disconnect mid-delegation and reconnect replay | Sarah | **PASS WITH CAVEATS** | **8.43 s** | **8.43 s** | **421.0 s** (399,934 tokens) | `start_background_task`, no `delegate_task` | Disconnected while `state=running`. Finished offline with `spoken_at=None`. Attempt 1 cut without `played` left `delivery_attempts=1, spoken_at=None`. Clean reconnect delivered `dt6e58144c440d35020f5e1f11b0d47f92-2` with **`replay=True`**, `outcome=completed`, 24.87 s audio, `played` receipt, and ledger `spoken_at` set. Caveat: first delivery after an offline finish carries `replay=False` per `service.py:686`. |
| **S6**: Intermediate updates and silence/spam check | Liam, Sarah | **FAIL** | 4.93 s to 14.50 s | **14.50 s** | Across S1 to S5 | 0 preambles, 0 cards, 0 `tasks` frames | Zero tool-chatter spam, but 4 of 7 warm turns were silent >8 s. Every background ack also appended trailing `" OK."` in display text. |

## Code and Runtime Audit

### Verified on `f22e3d1`
- `server/slate/agent/runtime.py:24-37`: `TOOLSETS` excludes `"delegation"`. Verified at runtime: `"delegation" in TOOLSETS == False`.
- `server/slate/agent/guard.py:35-55, 80-137`: `READS` omits `"delegate_task"`. Calling `guard.review("delegate_task", ...)` returns `"Run delegate task, which may change something"`. Inside read-only background tasks, `Tasks.requested` at `server/slate/tasks/service.py:508-513` auto-denies any approval request, making subagent spawning impossible in read-only tasks.
- `server/slate/voice/session.py:61-86, 629-634`: `READ_TOOLS` omits `"delegate_task"`, `"browser_wait"`, and `"start_background_task"`. Calling `start_background_task` immediately sets `held = True`, suppressing any spoken preamble and causing 7.1 s to 10.4 s of silence before `"Started in the background..."` plays.
- `server/slate/agent/device_mcp.py`: Exposes `start_background_task`, `schedule_task`, `set_home_location`, `report_outcome`, `run_python`, and device code/commands. Has **no** `list_tasks` or `get_task_status` tool.
- `server/slate/tasks/routes.py:145-148`: `GET /api/tasks` uses `require_current(request)` device-token auth, not turn-scope bearer auth, so `slate-device` MCP cannot query it.
- `server/slate/tasks/records.py:48-76` and `server/slate/tasks/service.py:390-399, 465-485`: `Task` has no `current_step`, `progress`, or `steps` fields. `Tasks.observe()` updates only the in-memory `RunTrace` for `judge.py` and never writes milestone progress to the ledger or pushes screen `task` cards.
- `server/slate/tasks/records.py:18`: `SUMMARY_LIMIT = 600` clipped S1's multi-option comparison summary mid-sentence at 597 characters.
- `server/slate/agent/agent.py:19-55`: `INSTRUCTIONS` forbids intermediate updates (`"Don't say later progress updates"`), never mentions parallel delegation or status checks, and asks the agent to say `"OK"` after `start_background_task`, which leaks `" OK."` into `shown` at `server/slate/voice/session.py:556`.
- `server/slate/agent/runtime.py:114`: Sets `agent={"max_turns": "unlimited"}` with no wall-clock or step cap for background workers, allowing S1 to loop through >50 browser calls over 12.5 minutes.

### Hermes Delegation Internals Audit (`.local/hermes`)
- `tools/delegate_tool.py:720-726`: Top-level model calls always pass `background=True`.
- `gateway/platforms/api_server_runs.py:712, 818`: For `POST /v1/runs` with `session_id` and no `conversation_history`, Hermes sets `session_history_delivery = "1"`.
- `tools/delegate_tool_dispatch.py:242-276, 422-425`: Because `session_history_delivery` is `"1"`, `_resolve_async_wake_sid` returns `origin_wake_sid` and detaches the batch asynchronously with **no model wake**, returning `{"status": "dispatched", "mode": "background"}` immediately. Setting `HERMES_SINGLE_QUERY_SESSION="1"` on worker runs or forcing synchronous batch execution hits line 252 and runs the parallel batch synchronously via `DaemonThreadPoolExecutor` so all parallel children join inside Slate's own background worker.
- `tools/delegate_tool_toolsets.py:14-22, 56-65`: Children are automatically stripped of `delegate_task`, `clarify`, `memory`, `send_message`, `cronjob_manage`, and `kanban`.
- `tools/delegate_tool_child_run.py:840-861` and `tools/delegate_tool_config.py:42-59`: Child worker threads inherit `slate-guard`'s `pre_tool_call` hook and default to `subagent_auto_approve = False` (`_subagent_auto_deny`). Warning: `contextvars.copy_context().run` copies the parent's approval context into child threads, so Opus must verify with a unit/integration test that a guarded tool inside a child either denies cleanly in read-only workers or routes approvals safely without breaking `RunTrace` pairing (`decision.crowded` in `server/slate/tasks/judge.py:81-87`).

### Remaining Gaps Even After Workstream T (`origin/blob/b0b920a7`) Merges
Workstream T adds 8 s auto-handoff (`HANDOFF_SECONDS = 8.0`), `{"type":"tasks","running":n}` status-bar dot, `device_state` resting-gated delivery, and a `task_card` on start. Even with T merged, all of the following remain broken:
1. `"delegation"`, `guard.py`, `READ_TOOLS`, and the Hermes `api_server` async-detachment trap are still unaddressed.
2. `device_mcp.py` still has no `list_tasks` tool, and `Task` records still lack live `current_step` / milestone tracking. Worse, T's 8 s handoff creates a fresh Hermes `Agent` session for the next turn, so asking "how is that going?" after an 8 s handoff has zero conversation history of the task.
3. In `origin/blob/b0b920a7:server/slate/voice/session.py:914-926` (commit `ca6d8d8`), `say_preamble` calls `utter()` which sets `spoke = True`, and `wait_or_hand_off` aborts handoff if `spoke` is true. Any turn that speaks a preamble before a long tool call loses the 8 s automatic background handoff.
4. `compose.py:227-235` `task_card` never passes `steps` even though `server/slate/screen/cards.py:129-135` and TFT firmware already support up to 3 steps with `done`, `active`, and `todo` states.

## Ranked User-Visible Gaps and Minimal Opus Fix Spec

### P0: Enable Safe Parallel Subagent Delegation Without Async Orphaning
- **Root causes**:
  - `server/slate/agent/runtime.py:24-37`: `"delegation"` missing from `TOOLSETS`.
  - `server/slate/agent/guard.py:35-55`: `"delegate_task"` missing from `READS`.
  - `server/slate/voice/session.py:61-86`: `"delegate_task"` and `"browser_wait"` missing from `READ_TOOLS`.
  - Hermes `gateway/platforms/api_server_runs.py:712` + `tools/delegate_tool_dispatch.py:252, 265-270`: async detachment with no model wake on `/v1/runs`.
  - `server/slate/tasks/judge.py:81-87, 96-102`: concurrent subagent tool events inside a parent that also ran an approved action can mark `decision.crowded = True`.
- **Minimal fix spec**:
  1. Add `"delegation"` to `TOOLSETS` in `server/slate/agent/runtime.py` and configure `delegation: {max_concurrent_children: 4, max_spawn_depth: 1, subagent_auto_approve: false}` in `write_profile()`.
  2. Add `"delegate_task"` to `READS` in `server/slate/agent/guard.py` (spawning itself is safe because every child runs with `slate-guard` active and `DELEGATE_BLOCKED_TOOLS` stripped; keep child approvals denied in read-only runs and verify via test that no child can bypass `slate-guard`).
  3. Add `"delegate_task"` and `"browser_wait"` to `READ_TOOLS` in `server/slate/voice/session.py`, and add a friendly tool label `("delegate_task", "Splitting up the work")` on the T branch.
  4. Force synchronous parallel batch join inside Slate background workers (either by configuring Hermes `delegation` or setting `HERMES_SINGLE_QUERY_SESSION=1` for background worker runs or passing `conversation_history: []` only on stateless worker runs where `api_server_runs.py:712` sets `session_history_delivery = False` when `conversation_history` is non-empty, or a clean Hermes config flag) so `delegate_task` runs children in parallel threads and returns the joined JSON in the same worker turn. Verify with a real Hermes test that 3 parallel tasks complete concurrently and return all results plus per-child failures honestly.
  5. Update `server/slate/tasks/service.py:TASK_INSTRUCTIONS` to instruct background workers to split multi-part lookups (comparing multiple products, checking multiple sites, planning multi-part trips) into one parallel `delegate_task(tasks=[...])` call and report both successes and any failed/unconfirmed parts honestly.

### P0: Add Scoped `list_tasks` Tool and Live Task Progress Milestones for "How is that going?"
- **Root causes**:
  - `server/slate/agent/device_mcp.py`: no `list_tasks` / `check_tasks` tool.
  - `server/slate/tasks/routes.py:145-148`: `GET /api/tasks` requires device token, not turn scope.
  - `server/slate/tasks/records.py:48-76` and `server/slate/tasks/service.py:465-485`: `Task` stores no live step progress.
- **Minimal fix spec**:
  1. Add optional lightweight progress fields on `Task` (or live in-memory progress map merged into snapshots so we don't thrash Modal Dict writes on every tool call): `current_step: str | None` (human label of active tool or subagent batch), `steps: list[dict]` (up to 3 concise milestones with `done`/`active`/`todo`), `tools_completed: int`, and `started_at: float`. Update this map inside `Tasks.observe()` on `tool.started` / `tool.completed` / `approval.request`.
  2. Add `GET /api/tasks/status` in `server/slate/tasks/routes.py` authenticated by `Scoped` turn token (valid for active turns only via `service.require_turn(token)`), returning active running tasks (with `id`, `title`, `state`, `elapsed_s`, `current_step`, `steps`, `pending_approval`) and recent finished/failed tasks (last 5 with `title`, `state`, `spoken`, `summary`), plus scheduled jobs.
  3. Add `list_tasks` tool to `server/slate/agent/device_mcp.py` calling `GET /api/tasks/status` with the turn scope, and add `"list_tasks"` to `READ_TOOLS` in `server/slate/voice/session.py` and `READS` in `server/slate/agent/guard.py`.
  4. Update `server/slate/agent/agent.py:INSTRUCTIONS`: when the user asks "how is that going?", "what are you working on?", or "what tasks are running?", always call `list_tasks` and answer truthfully from the returned ledger state (`"Still working on ..."` with current step and elapsed time, or `"Finished ..."` / `"Failed ..."`), never guessing from chat history.

### P1: Eliminate >8 s Silence Gaps and Fix T's Preamble-vs-Handoff Conflict
- **Root causes**:
  - `server/slate/voice/session.py:61-86, 629-634`: `start_background_task` is not in `READ_TOOLS`, holding preambles until acceptance finishes (7.1 s to 10.4 s silence in S1, S2, S5).
  - `origin/blob/b0b920a7:server/slate/voice/session.py:914-926`: `say_preamble` sets `spoke = True`, which cancels T's 8 s automatic background handoff.
  - `server/slate/voice/session.py:554-557`: trailing `"OK."` leaks into `shown` display text after background task acceptance.
- **Minimal fix spec**:
  1. Track `substantive_speech` separately from `preamble_spoken` on the T branch so speaking a short preamble ("Looking up those three sites now.") does **not** disable the 8 s automatic background handoff if tools then run long.
  2. Emit `task` card frames (`cards.py:129-135`, checked via `verdict()`) with live `steps` when `start_background_task` or `list_tasks` runs, and suppress `"OK"` from `shown` when `trace.accepted` or `trace.scheduled` already published acceptance text.
  3. Merge `origin/lat/link-keepalive` (5 s/15 s turnless keepalive) so idle devices waiting on multi-minute background tasks never suffer silent Modal WebSocket drops like we hit during S1/S2.

### P2: Worker Wall-Clock Cap and Summary Budget Hygiene
- **Root causes**:
  - `server/slate/agent/runtime.py:114`: `max_turns: "unlimited"` let S1 burn 751 s (>50 sequential browser calls) and S5 burn 421 s (399,934 tokens).
  - `server/slate/tasks/records.py:18`: `SUMMARY_LIMIT = 600` truncated S1's spoken summary mid-sentence.
- **Minimal fix spec**:
  1. Set a bounded turn/wall-clock budget on background workers (for example 25 turns or 180 s with a graceful wrap-up prompt) so a blocked popup never causes a 12-minute loop.
  2. Enforce concise 2-sentence spoken summaries (<= 450 chars) in `TASK_INSTRUCTIONS` and clip at sentence boundaries rather than mid-sentence when exceeding `SUMMARY_LIMIT`.
  3. Consider setting `replay: true` when delivering a task that finished while the device was disconnected after the originating turn, or document clearly that `replay: true` is specifically for retry attempts (`delivery_attempts > 0`).

## QEMU TFT Simulator Evidence

Ran `uv run python scripts/check_tft.py --skip-voice --skip-faults` with isolated `PLATFORMIO_CORE_DIR=~/.platformio-usim-delegation` and `SLATE_QEMU=~/esp/qemu-slate-o/build/qemu-system-xtensa`: **0 failures** across all bit-exact ST7789 frame checks, including replayed announcement (`replay-1`) clearing an unsuccessful turn and `played` receipt verification.
Saved 240x320 TFT screenshots under `experiments/usim/delegation/screenshots/`:
- `05-thinking.png`, `13-background.png`, `14-completed.png`, `15-unsuccessful.png`, `16-unable.png`, `17-interrupted.png`, `21-approval.png`
- `73-cloud-thinking.png`, `74-cloud-card-thinking.png`, `75-cloud-card-done.png`, `76-cloud-unsuccessful.png`, `77-cloud-replay.png`, `78-cloud-interrupted.png`
- Full measurements in `experiments/usim/delegation/tft-measurements.json`.

## Cleanup Verification

- Stopped all experiment Modal apps cleanly via `modal app stop -y` (never `modal container stop`): `slate-usim-delegation`, `slate-usim-delegation-stt`, `slate-usim-delegation-tts`, `slate-usim-delegation-browser`. Verified zero running `slate-usim-delegation*` apps remain.
- Deleted `/hermes/auth.json` from `slate-usim-delegation-hermes` after stopping the container (catching the container exit `save()` rewrite) and confirmed its absence via `modal volume ls`.
- Verified live `slate-hermes` `/hermes/auth.json` SHA-256 prefix is unchanged: `b21cd672dbf76c0f` before and after.
