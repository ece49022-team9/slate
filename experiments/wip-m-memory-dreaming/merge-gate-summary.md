# Workstream M Merge-Gate Evidence (m/memory-dreaming-integrated @ e1bd06c)

- Integration base: e5687bb (workstream A + workstream L + fix/offline-banner on overnight/new-display 816015a)
- Merged head: e1bd06c on branch `m/memory-dreaming-integrated`
- Backup evidence branch: `wip/m-memory-dreaming`

## Web Entry Bundle Budget
- `m/memory-dreaming-integrated` alone: `entry=44072B (14601B br)`, `html=12475B (3053B br)`, `wire=36990B` (928 B raw headroom under 45,000 B)
- With `fix/sse-close-clean` (`c6b95f7`) merged in scratch copy (zero conflicts): `entry=44169B (14624B br)`, `html=12475B (3044B br)`, `wire=37004B` (831 B raw headroom under 45,000 B, 376 B brotli headroom under 15,000 B). `Memory-*.js` is a lazy 10.97 kB chunk; `deviceApi-*.js` is a lazy 1.29 kB chunk.

## Checks
- `make check`: exit 0 (board check, ruff check, ruff format, oxlint, tsc + vite build, 494+ Python unit/property/TFT tests, 88/88 web tests, perf budget).
- `make sim-check` (scratch copy with workstream X commits `1cd4481 7f66ff3 d0ea746 7c29809 71b39e0`, private `~/.platformio-m-sim`, patched QEMU): all 9 checks passed (`mic`, `display`, `speaker`, `device`, `resources`, `cloud_link`, `ble_setup`, `onboarding`, `breadboard` with deterministic match `7f596fc17a481299`).

## Integrated Live Probe and Migration Rehearsal (APP=slate-mem-exp on e1bd06c)
- Live `slate-hermes` inspection: `hermes/memories/` on the live `slate-hermes` volume is currently empty (0 files).
- Rehearsal: seeded `slate-mem-exp-hermes` with multi-entry Hermes `USER.md` (3 entries) and `MEMORY.md` (3 entries) before deploy.
- Migration result on boot: 3/3 `USER.md` entries migrated to `preferences/user` (`source: migrated:USER.md`, `explicit: true`), 3/3 `MEMORY.md` entries migrated to `general/hermes` (`source: migrated:MEMORY.md`, `explicit: true`), 0 missing, `MEMORY.md` index links present.
- Live voice store turn (`"Please remember that my guitar is a Fender Telecaster and I practice on Tuesdays."`): end-of-speech to first audio **5,228.1 ms** (preamble spoken, STT 661.7 ms, TTS 406.9 ms).
- Reconnected recall turn (`"What guitar do I play, when do I practice, and what am I allergic to?"`): answered `"You play a Fender Telecaster, practice on Tuesdays, and are allergic to tree nuts."` in **4,256.9 ms** end-of-speech to first audio (recalled both the newly stored voice fact and the migrated `USER.md` allergy).
- Live LLM dream run (`dream-20261201-203820-fa2354`, 12 conversations): preserved all migrated explicit entries and all source links.
- Cron schedule: `nightly_dream` deployed on Modal with `schedule=modal.Cron("0 9 * * *")` (09:00 UTC daily).
- Cleanup verified: `slate-mem-exp` and `slate-mem-exp-stt` stopped, `hermes/auth.json`, `hermes/memories`, and `slate/memory` removed from `slate-mem-exp-hermes` (`remaining: NONE`), local copies removed.
