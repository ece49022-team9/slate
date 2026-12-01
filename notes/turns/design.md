# Slate states v3 (workstream T)

Picture: state-diagram.png. Two layers: the device life cycle (off, boot, setup, updating, deep sleep) and, while running, one pure firmware module (firmware/main/turn_machine.*) that owns every turn state and transition, with a Python twin (server/slate/turns.py) that property tests hold equal to the firmware on random traces.

## Why the second "Hey Slate" missed
After an answer the wake word stayed off until the speaker drained plus up to 1 s, then the detector reset and needed another 1 s of warmup, with nothing on screen. On top of that, today's end-of-turn detector sits only about 3 dB above the board's room noise, so a single noise spike restarts its silence count: on the real board's room noise it never finished in 32% of turns and held the device in listening (wake word off) for up to 20 s. Fixed by: the wake model now runs all the time and only its detections are gated, disarmed time drains the post-detection lockout, end of turn moved into the turn machine with a 10 dB margin and spike tolerance, and a follow-up window means the second "Hey Slate" is not needed at all.

## Running states
| State | Mic | Wake word | Screen, haptics | Ends when |
|---|---|---|---|---|
| Idle | stays on the board | on | home screen | wake word, hold, announcement |
| Listening | sent to cloud | ignored | cyan ring, live transcript | end of turn, release of a hold, quick press cancels, 5 s with no speech |
| Thinking | closed | on (replaces the turn) | thinking eyes, tool label | first reply audio; at 8 s the server hands the task to the background and says so |
| Speaking | closed | off until spoken "stop" lands | speaking orb | reply played, quick press stops, hold stops and listens |
| Follow-up | on the board only | on | eyes open, ring shrinking over the window, no sound | near speech, hold, quick press, window ends |
| Approval | closed, except an 8 s answer window when the server asked for a spoken answer and the question played in full | on (new turn replaces it) | "Hold to approve" card, ring fills over 1 s, tick and "Release to approve" when full; while the answer window is open the card reads "Say yes or hold the button" | a spoken answer the server judges yes or no, release between 1 and 3 s approves, quick press or early release declines, a longer hold answers nothing, server clears it, a lost link drops the screen (the server asks again) |
| Muted | off | off | mic-off icon always on the status bar | double press; hold gives one turn |
| Error or offline | closed | on | 1.5 s notice, never shown as done | timer, quick press, hold when online |
| Live call | sent | off | call screen | any press, call ends |

Status bar in every running state: mute icon, Wi-Fi, battery with charging bolt (CHG_STAT, PGOOD), and a small background-task dot with a count.

## Button, matching Siri on iPhone and HomePod
Apple's iPhone guide: "press and hold the side button while you ask a question or make a request"; Siri also ends on its own pause detection (Siri Pause Time); a quick press of the side button locks the phone, which dismisses Siri, and never starts it.

| State | Quick press (acts at once) | Hold (from 300 ms) | Second press within 400 ms |
|---|---|---|---|
| Idle | hint "Hold to talk, or say Hey Slate" | talk while held | mute |
| Listening | cancel | keep listening until release | also mute |
| Thinking | cancel | cancel and talk while held | also mute |
| Speaking | stop | stop and talk while held | also mute |
| Follow-up | close the window | talk while held | also mute |
| Approval (also inside the answer window) | decline | fill the ring; release between 1 and 3 s approves, earlier declines, later answers nothing; while held, speech in the window opens nothing | the first press already declined; the second adds mute |
| Muted | hint "Double press to unmute" | one turn, then muted again | unmute |
| Error | dismiss | talk while held | mute |
| Live call | hang up | hang up | also mute |

No gesture waits: the first press always acts at once, and the second press only adds mute on top, since stopping first never conflicts with muting. Touching the button while Slate talks silences it at once (on button down), so a hold never records Slate's own voice. A second press that is held still counts as a double press.
Long silent holds are device gestures: BOOT held 5 s with no speech reopens setup; the power button held 6 s with no speech turns Slate off, with a haptic pulse each second from 4 s and "Keep holding to turn off" on screen. A hold where speech was heard never powers off.

## Timing
- End of turn after speech: 300 ms once the server says the sentence is done (pause head of our own Kyutai speech-to-text model plus the transcript), 800 ms with no hint, 2 s when the sentence looks unfinished ("and", "um", a dangling number). Turn cap 30 s, 60 s while held.
- Measured on the real board's room noise and 24 board-recorded phrases, 240 trials: today's detector ends 68% of turns, median 1.9 s after speech, p90 4.3 s; the turn machine ends 100%, median 815 ms with no hint, 610 ms with a done hint arriving 600 ms after speech (board-endpoint.json).
- Follow-up window: 5 s, 8 s when the answer ended in a question, starting 300 ms after the last sample has played.

## Hearing itself
No echo canceller on the board, so: mic not sent and wake word off while Slate talks; the follow-up window and the wake word reopen 360 ms after the speaker buffer drains (300 ms guard plus the 60 ms I2S tail), not when the server finishes sending (Home Assistant's satellites talked to themselves by reopening early). Interrupting is by button today. Opus's review checked the numbers: at 3 cm the reply's room tail is 22 to 43 dB under the follow-up floor after 300 ms, so the guard is generous; the real risks were the wake word arming at drain and a hold opening the mic before the flush, both fixed.
Spoken "stop" (stretch S1.1): Espressif's AFE echo canceller, fed with the samples we already hold for playback, plus a "stop" keyword (ESP-SR MultiNet text command or a microWakeWord "stop" model from K2's pipeline). What is missing before it can meet 0.5 s: the board's own speaker-to-mic echo level and delay (script for the orchestrator to run below), the AFE's CPU on the S3 beside the wake model and TLS, and a "stop" model. Until those numbers exist, button barge-in stays.

## Follow-up privacy
Nothing from the window leaves the board unless speech starts near the device: at least 12 dB over the room floor, above -42 dBFS (people at arm's length read -30 to -35 dBFS on the board; a TV across the room is quieter), and no more than 8 dB under the user's own level in the turn just answered, for 160 ms. In a noisy room (floor above -50 dBFS, such as music or a TV on) there is no follow-up window at all, as Alexa does during media. The room floor is a 3 s minimum-statistics estimate (10th percentile), seeded from the wake task's floor, so a loud room cannot hold a turn open. Then 300 ms of pre-roll and the live audio go up. The server counts the turn only with a real transcript of two or more words that is not filler ("uh", "hmm", "okay") and otherwise cancels it silently and keeps nothing.

## Announcements, background work and approvals
- The device tells the server whether it is resting (idle or muted) or busy on every change. The server holds background results (1.5), scheduled work (1.6) and approvals until the device is resting, never cutting the user off, and retries at the next resting report rather than the next connection.
- Muted still speaks announcements: mute is the mic, not the speaker; the mic-off icon stays on screen.
- A task longer than 8 s hands off to the background (1.4): Slate says "This will take a bit, I'll tell you when it's done", returns to idle with the background dot on the status bar, and later speaks the result or the failure (1.5).

## Voice approvals (Dec 1, with the approval session 25b23cd5)
Sudarshan allowed approvals by voice. The server, not the agent, judges the answer from the user's own words (exact yes or no phrases first, then a small classifier with a high bar; unclear asks once more, then leaves it to the button) and records the transcript as evidence. On the device:
- The approval frame carries "voice": true when the server will take a spoken answer. The final reply that asks the question carries "answer_for": <request_id>.
- Only when both match the pending approval, and only after the question's last sample has played plus the 360 ms guard, does the device open an 8 s answer window inside APPROVAL. A question the user talked over, a reply without answer_for, an approval without voice, a muted device, an offline device or a room too loud for the user's own level opens nothing: the card stays and the mic stays closed, exactly as before.
- The window follows the follow-up privacy rules: nothing leaves the board until near speech (12 dB over the room floor, above -42 dBFS, no more than 8 dB under the user's own level, 160 ms), then 300 ms of pre-roll and the live audio go up as a turn with origin "approval". That turn keeps the approval pending; any other turn origin still replaces it.
- The card reads "Say yes or hold the button" while the window is open. The buttons keep their meaning inside the window: a quick press declines, a hold of 1 to 3 s approves, and while the button is held, speech opens nothing. The wake word still starts a new turn that replaces the approval.
- The server ends the answer turn with approval_cleared once decided, or with another final reply carrying answer_for to ask once more, which opens the window again. An old server never sends voice or answer_for, so nothing changes for old pairs.

## Haptics (PCB DRV2605; breadboard falls back to the screen only)
Quick press: short tick. Hold start: firm click. Mute on: two falling ticks. Mute off: two rising ticks. Approval confirmed: long strong buzz; declined: double tick. Power-off countdown: one pulse per second from 4 s. Task completed and notification: the submitted cues.

## Volume and mute without volume buttons
Voice: "turn it down", "set the volume to 40 percent", "stop listening" (mutes after the reply). Web app: volume slider and a mute switch. Remote mute is allowed because it only closes the mic; unmuting is only ever on the device.

## Requirements this covers (Product-Level Requirements, Oct 3)
- Requirement 5, distinct screens: idle, listening, thinking, and three outcome screens after a turn or a background task, driven by the server's typed outcomes: completed (green check), unsuccessful (the task ran and failed), unable to continue (declined or expired approval, a service down). Wi-Fi or cloud loss mid-turn shows Interrupted, which is in the unable-to-continue family and is never shown as completed (2.3). Each outcome has its own eyes, color and haptic, and stays on screen while the follow-up ring runs.
- Requirement 6, physical mute, unmute and stop: quick press stops, a second press mutes or unmutes (test_requirement_6_physical_mute_unmute_and_stop).
- Requirement 7 and 2.2: the Wi-Fi or cloud indicator on the status bar is always visible while the link is down, separate from the 1.5 s error notice.
- Stretch S2, no mic audio while idle or muted: idle audio never leaves the board (only the on-device wake word hears it). Hold while muted gives one turn, then muted again (Sudarshan confirmed Dec 1); MUTED_HOLD_OPENS_ONE_TURN in turn_machine.h is the one-line switch. Nothing remote can open the mic while muted (test_nothing_remote_opens_the_mic_while_muted).
- Approval and power (dc4e7d4): while an approval waits, a long silent hold never powers off. The device drops its approval screen the moment the server clears it, so the first answer from the button, the web app or the server wins.
- Status LED D1 (GPIO48, PCB): solid while muted, fast blink while listening or in a call, slow blink in the follow-up window, a short heartbeat otherwise. Only the device's own mute state drives it, so no cloud state can hide that the mic is off. Charging LEDs D4 and D5 are hardware.
- Live calls hang up by themselves after 60 s with no speech near the device (the Oct 21 decision).
- Bluetooth pairing confirm: proposed to workstream O as a quick press on the device to accept the code shown on screen, on top of the passkey, so it can only add physical presence and never weaken pairing.
- One source for every press and power timing: turn_machine.h (BUTTON_HOLD_MS 300, BUTTON_DOUBLE_MS 400, APPROVE_HOLD_MS 1000, SETUP_HOLD_MS 5000, POWER_COUNTDOWN_MS 4000, POWER_OFF_HOLD_MS 6000); power.cpp now reads them instead of its own 2 s.

## Life cycle
Off -> boot (power press or USB) -> setup (no network or token) or idle. Setup also from BOOT held 5 s silent or the server's setup frame. Updating (S2.1): only offered while idle; mic closed and wake off until reboot. Deep sleep at 5% battery when not charging, after saying so; power press wakes. Low battery at 15%: red battery on the status bar and one notification cue. Power off needs the D3 BAT54C diode that ORs PWR_HOLD and the switch into the regulator enable; it is not fitted yet, so on USB power "off" becomes deep sleep and the screen says so.

## Where this differs from the submitted Software Overview Report (Appendix 2)
- "A long press toggles microphone mute" becomes: hold is push to talk, a second press within 400 ms mutes, and a long silent hold is power off (6 s) or setup (BOOT, 5 s).
- The six states (IDLE, LISTEN, MUTE, TRANSCRIBE, RESPOND, ERROR) stay as the screen states; the turn machine adds follow-up, approval and live call, and the life-cycle layer adds off, boot, setup, updating and deep sleep.
- Requirement 5's outcome screens keep F's Interrupted screen for Wi-Fi loss, as the unable-to-continue family; the report can name it that way.
- "A spoken reply never approves" (CONTEXT.md, Nov 30) is reversed by Sudarshan's Dec 1 decision: a spoken yes or no now answers an approval, judged by the server from the user's own words in a turn the device opens only inside an answer window the server asked for, after the question played in full. The button still works everywhere, and the report should describe approvals as "by voice or by the button".
- Stretch S2 ("no microphone audio while idle or muted") should be reworded to: no microphone audio leaves the device while idle or muted, except during an explicit button hold while muted; nothing remote can ever open the mic while muted.
- Unchanged: a single press stops the active interaction; Wi-Fi or cloud loss ends the turn, clears audio and shows an error, never a completion; a buffer overflow goes to error and back to idle; the power button wakes from deep sleep; haptic cues for completion and notification.

## Decisions taken (Sudarshan, Dec 1)
1. Follow-up cue: the shrinking ring, no sound.
2. Button: do what Siri does on an iPhone.
3. Hold while muted: one turn, then back to muted.
