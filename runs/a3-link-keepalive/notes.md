Link keepalive (lat/link-keepalive) run outputs and notes, Dec 1 2026.
- probe-freeze/stop: scripts/link_probe.py against experiment app slate-link-exp (placeholder Hermes login, no live login copy).
- control.py: plain websockets client, default 20 s ping, no keepalive; backend frozen with SIGSTOP stayed open 90 s.
- run_cloud_link.py: check_cloud_link with the heap floor reported, not fatal; base overnight/new-display fails it too (heap min 18892 < 32768).
- bb logs: check_breadboard speaker tone mismatch fails identically on base and branch.
