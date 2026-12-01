Link keepalive (lat/link-keepalive) run outputs, Dec 1 2026.
- probe-*: scripts/link_probe.py on experiment app slate-link-exp (placeholder Hermes login, no live login copy; app, volume, ledger and secret deleted after).
- control.py: plain websockets client, default 20 s ping, no keepalive; a backend frozen with SIGSTOP stayed open over 90 s.
- run_cloud_link.py: check_cloud_link with the heap floor reported, not fatal; base overnight/new-display fails it too (heap min 18892 < 32768, base-cloud-link.log).
- bb and sim-speaker logs: speaker tone mismatch fails identically on base and branch.
- cloud-link-final-4.log is the run on the final firmware.
