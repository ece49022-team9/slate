# Two linked Slates on v28 code (3f8a318), slate-mdev-exp, Dec 1 2026 1:10 PM ET

Two devices linked through the real routes: Probe Slate A (ed8ca800c0f8d85e) by POST /api/devices, Probe Slate B (72c91d6ed5365d02) by a claim code redeemed at POST /api/devices/claim (link.log). Both connected at 13:10:46 over TLS WebSockets with their own tokens and stayed up 180 s (presence.py).

- Server 13:10:46: A's session 23d74a1a... connected, got its glance, then "Device 23d74a1a... replaced by a new connection" when B connected. Distinct device ids, so one Slate evicted another.
- B's own connect then sat inside VoiceSessions.connect for 180 s (no "connected" line for B; both socket CONNECTs report 180.1 s), waiting on A's socket close, which Modal's proxy never completed until A's client left at 13:13:46.
- Neither client ever received a close frame, so real firmware would not even reconnect: A stays silently dead.
- Owner device list sampled every 5 s: 35 of 35 samples show both A and B offline (owner-online.log).
Files: client-a.log, client-b.log, owner-online.log, server.log (stream), server.full.log (timestamped), summary.json.
