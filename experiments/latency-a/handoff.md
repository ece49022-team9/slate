From workstream A (latency), wind-down handoff: three branches, merge-ready, not merged. Overnight/new-display here means the local 0cfccd5, which already has A-1 (lat/turn-latency).

1. lat/fast-search-on-overnight (03d93bc): lat/fast-search (20e9b48) with overnight/new-display already merged in (agent.py and session test conflicts resolved, keeping D's SCREEN paragraph). Merges cleanly; 146 tests across the voice session, agent, tasks, search cap, cloud, guard and profile suites pass.
What it does: when the cloud secret carries PARALLEL_API_KEY, the agent's web searches go through Hermes with Parallel one-shot search, so a search is a visible tool step and the one-sentence preamble plays during it. A separate slate-search Hermes plugin caps searches at 6 s and page reads at 20 s with no retries (the SDK default is a 600 s read timeout with 2 retries); Hermes's free-search rescue is off while Parallel is on. The preamble is only for look-up, memory and orb or screen tools, never before send, buy, post, pay or command tools.
Live (combined build: overnight 816015a plus this, delivery-quiet and feat/weather-card): 46 voice turns over 10 types, none over 10 s; news 4.0 s median (3.2 to 9.3), named and no-place weather 3.9 and 3.7 s, quick 2.9, store 3.7, recall 2.8, orb 3.8, approval question 4.1, background 6.1, schedule 4.4. The final heads were rechecked live: approvals still ask (the guard plugin loads next to slate-search), and the caps log at plugin load.
Live-app effect: the Makefile's CLOUD_KEYS now reads PARALLEL_API_KEY (with --no-exit-on-missing-only-secrets), so the next make cloud-setup on the live app turns Parallel on. Kill switch: make cloud-setup SEARCH=native rewrites the secret without the key and restarts the container; the choice sticks in that app's .local settings until SEARCH=parallel. Without the key, Hermes config and instructions match today.
Reviews: Opus twice, Neon twice. Everything medium or higher is fixed except one accepted residual: a preamble streamed as plain text (not Hermes commentary) could still be spoken before a send tool starts. That needs a non-Codex provider, and the prompt forbids it.

2. lat/delivery-quiet (9bf20b0, off origin/overnight; merges cleanly into today's overnight). Fixes the endless retry (one background result restarted 139+ times on slate-lat-exp, once per back-to-back turn).
What it does: a result the user talks over waits for quiet (10 s, doubling per talk-over up to 120 s) and is never dropped for that. A result the user dismisses counts toward the 8-try cap. Talked-over approval questions and notes are held instead of stranded or lost; a talked-over approval can still be said in a live call. Quiet timers stop with their connection. 13 new unit tests, most failing on the old code.
Live: 18 back-to-back turns with a backlog of 17 results; no result restarted twice, and one played 4.7 s after the turns stopped. Reviewed by Opus twice and Neon twice; all fixed.
Merge note: T's branch also edits deliver() and the Listener protocol. The conflicts are next to each other, so the resolution is mechanical: keep both.

3. lat/link-keepalive (af00b04, from my helper): the board reconnects after a silent socket. A device whose hello announces keepalive gets a turnless keepalive every 5 s; the firmware and the Python device drop and reconnect after 15 s with no frame. Simulator: noticed at 15.0 s, reconnected at 16.1 s. Live: noticed at 15.0 s against a frozen backend. Old devices see no change. Contract lines are in .local/sprint3/CONTEXT.md. It needs a board flash, and the orchestrator owns the board. Pre-existing heap-floor and speaker-tone sim failures are unrelated.

Also open, outside these branches:
- A background start sometimes gets 409 "This turn has ended" late in a long voice session, with the scope correct (2 of 5 in one run).
- The model sometimes still uses OpenAI's built-in search even with Hermes search on (one news turn at 9.3 s).
- Weather answers from search pages can be hours old; feat/weather-card's get_weather fixes that.

Backups: wip/a-latency (runs, probes, briefs), wip/a3-link-keepalive-2. Experiment apps are stopped. The Hermes login copy is deleted, and its refresh tokens matched live before deletion, so nothing rotated.

Standing rules to pass on: before anything merges, back it with watchdogs, probers, and Opus plus Neon reviews on the final diff; if production breaks because of our work, pause everything until it is fixed; back up hourly to wip with plain pushes.
