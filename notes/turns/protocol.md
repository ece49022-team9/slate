# Turn-taking frames (workstream T), additive

None of these change the three device commands (set_orb, show_text, get_status). Old servers ignore the new device frames and old firmware ignores the new server frames.

## Device to server
- start: {"type":"start","turn_id","origin"} where origin is "wake", "button" or "follow_up" (optional; absent on old firmware).
- device_state: {"type":"device_state","resting":bool,"muted":bool} on connect and on every change between resting (idle, approval waiting, muted) and busy (listening, thinking, speaking, follow-up window, error, live call). The server delivers announcements, background results, scheduled work and approvals only while resting, and retries at the next resting report.

## Server to device
- endpoint: {"type":"endpoint","turn_id","state":"pending"|"done"} only for the active recording turn; the device ends the turn after 300 ms of silence once "done", waits 2 s through pauses while "pending", and uses 800 ms with no hint.
- reply final frame, optional fields: "expects_reply": true opens an 8 s follow-up window instead of 5 s; "mute": true mutes after the reply finishes; "volume": 0 to 100 sets the speaker level.
- settings: {"type":"settings","volume":0-100,"mute":true} from the web app or voice. mute false is ignored: only the device unmutes.
- tasks: {"type":"tasks","running":n} (0 to 99) whenever the number of background tasks changes; shown as a dot with a count on the status bar.
