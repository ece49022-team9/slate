# Home location follow-ups (fix/home-followups)

Probe setup: experiment app slate-homefix-exp (Modal profile sudarshan-1), stopped after the run, Hermes login copy deleted.

- runs/before-*.png and runs/after-*.png: setup step and device page, desktop 1280x900 and phone 390x844, before (816015a) and after.
- runs/before-access-log.txt: GET /api/places/near?latitude=40.4259&longitude=-86.9081 in the access log before.
- runs/after-access-log*.txt: POST /api/places/near with no coordinates in any log line after.
- runs/voice-probe.jsonl and runs/voice-latency.txt: real voice turns before and after, with and without a home, end of speech to first audio per stage.
- runs/after-no-home-task.json: a background task with no home reports that Slate does not know where it lives.
- runs/live-call-move*.txt: a live call where the user moves Slate mid-call; the call stays up and answers in Chicago time.
- runs/board-connect-frames-after.json: the glance frame a board gets on connect, unchanged.
- runs/perf-budget.txt: main script size with fix/sse-close-clean c6b95f7 merged, base and branch.
- runs/sim-check.log, runs/sim-tft-check.log, runs/make-check.log: simulator and repo checks.
- scripts/: the probe scripts, wav/: the synthesized test utterances.

Browser geolocation was blocked in the agent browser, so the probes replace only navigator.geolocation with a fixed street-level point; the page code, server and OpenStreetMap are real.
