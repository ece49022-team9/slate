# Multi-device sessions fix (branch fix/multi-device-sessions), Dec 1 2026

## Reproduction on v28 code (3f8a318), slate-mdev-exp, 1:10 PM ET
before/FINDINGS.md: two devices linked through the real routes (A by POST /api/devices, B by claim code), both connected over TLS. A was "replaced by a new connection" when B connected; B then sat in the connect lock 180 s waiting on A's socket close; neither client got a close frame; owner device list showed both offline in 35 of 35 samples.

## Single-board differential, v28 versus branch (in process, real app, fakes only at STT, TTS, agent)
differential.py, differential-old.json, differential-new.json: legacy token board (11 steps) and one linked board (14 steps): command turn with set_orb receipt, chat turn, background task turn, announcement without played receipt, reports, online, reconnect replacement (old socket closed 4000), replay on reconnect (-2, replay true), device token refused as a turn scope (409), turn after reconnect, offline after close. Frames identical old versus new after normalizing random ids. differential-timing.txt: whole scenario 3.58 s old, 3.66 s new (in-process, five runs each).

## Live probes on slate-mdev-exp (real Kyutai STT on slate-mdev-exp-stt, Gemini TTS, Hermes with a copy of the live login, two QEMU sim firmware images over TLS WebSockets with two linked tokens)
- after/ (build c658513, before the Opus fixes): both online, commands only on their own device, B power-cycled without touching A, background result routed only to A.
- after-replay/: rebooted both; the result replayed only to A.
- after2/, after3/ (build 4c1c72c): A replayed and played its pending result on boot, B nothing; B's result spoken only on B.
- final/ (build ffc904c, the head): report.json, serial-a.log, serial-b.log, server.full.log. Zero "replaced by a new connection" lines; A held one server session 14:27:56 to 14:35:56 while B ran seven turns, a background task, a power-off and a rejoin; both online together in 84 of 96 owner samples; set_orb receipts only on the turn's own device; B's background result went only to B.
- final2/ (build d2ebdf2, the head after the third Opus round): zero "replaced by a new connection" lines; A connected once at 14:50:30 (its earlier serial disconnects are boot-time handshake retries before the first connect) and held that one session for the whole 12 minute run while B ran five turns, a background task, a power-off and a rejoin; both online together in 119 of 130 owner samples; set_orb receipts only on the turn's own device; B's background result went only to B and its played receipt marked it spoken.

## Reviews
Three Opus rounds. Round one: eight defects (double play of unattributed results, clears to the wrong device, removed devices stuck, a shared clear lock, replay change on reconnect, store traffic, legacy results on linked Slates, two broken bench scripts). Round two: busy-retry spin, stale snapshot double play, replay order. Round three: busy spin across 3+ Slates, removal wired after startup recovery, retire skipped on a failed close, approvals pinned on a cancelled delivery. All fixed with a failing-then-passing test each; probes kept in /tmp/opus-review-mdev*.

## Cleanup
slate-mdev-exp, slate-mdev-exp-stt and slate-mdev-exp-browser stopped; the Hermes login copy deleted from slate-mdev-exp-hermes after the last stop (the stop hook had written it back once). Left in place: the experiment secret slate-mdev-exp-cloud, ledger Dict slate-mdev-exp-ledger and the hermes volume without a login.

## Merge with f22e3d1 (v32), Dec 1 2026 4 PM ET
Merged head e0632b9 on fix/multi-device-sessions (merge 06d77be, then efcdff7 and e0632b9).
- make check: 530 tests pass.
- differential-v32.json versus differential-merged.json: identical frames, legacy token 13 steps and one linked board 18 steps, now including saving a home while online (glance with the home's zone), A's spoken preamble before a tool, and the place given to the agent.
- v32-merge/: short live probe from a scratch tree (merged head plus 1cd4481 7f66ff3 d0ea746 7c29809 71b39e0 4bbab9f, QEMU qemu-slate-o, PlatformIO ~/.platformio-mdev): zero "replaced by a new connection" lines; A connected once at 16:31:06 and held that session to the end while B ran five turns, a background task, a power-off and a rejoin; both online together in 84 of 93 owner samples; orb receipts only on the turn's own device; B's background result went only to B.
- Cleanup: slate-mdev-exp, -stt and -browser stopped; Hermes login copy deleted after they stopped.

## Merge with 9914278 (v35 plus delivery-quiet), Dec 1 2026 5 PM ET
Merged head f2373ef on fix/multi-device-sessions.
- make check: 626 tests pass.
- differential-v35.json versus differential-merged35.json: identical frames on two runs, legacy token 15 steps and one linked board 20 steps, now including a background result announced and then talked over by a new turn (the announcement's first reply frame, then cancelled, then the new turn).
- v35-merge/: live probe from a scratch tree (f2373ef plus 4bbab9f; X's five sim fixes were already in the base): zero evictions; A held one session 17:01:53 to the end; B's background result was talked over at 17:07:20 ("talked over 1 times on device 72c91d6ed5365d02; it waits for 10 s of quiet"), redelivered as -2 at 17:07:42 and played on B only; B power-cycled without touching A; both online together in 79 of 92 owner samples.
- Cleanup: experiment apps stopped, Hermes login copy deleted.

## Merge onto e181d65 (v42), Dec 1 2026 7:40 PM ET
Head dd1ae48 on fix/multi-device-sessions, on top of the merge owner's b3ddec6.
- Fix: a turn approval opened without a known device was treated as the legacy slot, so a web answer's clear only targeted a disconnected legacy board (tests/test_access.py hung). An unknown owner now means every open Slate; sessions always pass their own slot.
- make check: 723 tests pass (1 skipped), no hang. The multi-device simulation failed once at seed 20 in 12 runs and passed the other 11; the message was not captured.
- Live probes on slate-mdev-exp (v42-merge-no-approval, -2, -3, v42-merge): four tries never got the agent to ask for an approval (it ran read-only, the guard passed the terminal and the browser click, and the last time it asked which folder). Every run: zero evictions, results only on their own Slate, A's disconnects only at boot.
- Web-answer clears are covered in process instead: test_access (real app, linked token, real device socket) and test_multi_device (owner known clears only its Slate, unknown clears every open Slate; fails on b3ddec6).

## Simulation flake chase, Dec 1 2026 8 PM ET (fix 8b2b3fd)
- Seed 20 alone passed 40 times; the full seed set failed once in 12 runs, at seed 15: "t3e9ba... was never spoken" (seed-chase/all.log), then 0 in 500 more.
- Cause: a Slate starting a turn while one of its results is announced (a talk-over) happened only by scheduling chance. Delivery-quiet then holds the result for 10 s of quiet, which the simulation's final check never waited for. force.py reproduces it every time: results {busy: 1, cancelled: 1}, "was never spoken".
- Fix in the test harness: delivery-quiet runs on 0.05 s / 0.2 s timers in the simulation, the settle step waits for pending quiet timers, a deliberate talk-over move runs in the seeded mix (with a "talked over" reachability witness), and TalkOverTests is a deterministic regression test that fails without the fix ("did not settle", "never spoken").
- After: 0 failures in 500 simulations (seed-chase/after.log); the module passed 3 of 3.
