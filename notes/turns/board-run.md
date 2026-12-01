# Real-board turn test (workstream T)

For the orchestrator, who owns the board on /dev/cu.usbmodem101 and the Mac speaker. Never change the Mac volume; leave it where Sudarshan keeps it (about halfway).

## What it needs
- The board on USB, online (provisioned and connected). Point it at the experiment app slate-turns-exp to get the server's end-of-turn hints; on the live app the board still works and uses its 800 ms default, but the hint numbers will be missing.
- The clips: /Users/sudarshan/Code/slate/.local/sprint3/turns/clips (42 natural-speech clips, 6 voices, each checked by transcript, made by scripts/turn_clips.py; manifest.json has each clip's speech start and end).
- Branch blob/b0b920a7 checked out (or its worktree /Users/sudarshan/.blob/worktrees/slate-b0b920a7).

## Commands (about 6 minutes in all)
```bash
cd /Users/sudarshan/.blob/worktrees/slate-b0b920a7
make flash FIRMWARE_ENV=slate-s3-voice-test-tft PORT=/dev/cu.usbmodem101
uv run python scripts/turn_board_test.py /dev/cu.usbmodem101 /Users/sudarshan/Code/slate/.local/sprint3/turns/clips --out /Users/sudarshan/Code/slate/.local/sprint3/turns/board-turns.json
```
Flashing takes about 1 minute; the test about 4 to 5 minutes. It plays clips with afplay through the Mac speaker and drives the button through the serial keys p (quick press), h (hold), j (release) and d (double press).

## What it does and what passes
1. Echo: key e plays a 1 kHz tone at three levels through the board's own speaker while logging the mic level every 20 ms. Reports how far each tone sits above the room at the mic, how fast it rises, and how long it takes to fall back after the tone stops. This is the number the spoken-stop decision needs (an echo canceller is worth turning on only if it can buy at least 25 dB).
2. For three voices (Bella, Daniel, River): "Hey Slate, what time is it right now?", then in the follow-up window and without the wake word "And what about tomorrow morning?", then right after that answer "Hey Slate, set a timer for two minutes." Each turn records speech end to leaving listening, speech end to the first reply audio, and that the follow-up opened. Then it stays quiet and times the window closing.
3. A held turn with a 1.2 s pause in the middle must stay one turn until release.
4. A quick press while Slate talks must stop it within 0.3 s.
5. Muted, "Hey Slate" must open nothing; a double press unmutes.

Pass: every turn starts (the follow-up without the wake word and the second "Hey Slate" included), speech end to leaving listening is at most 0.9 s at the median and 1.6 s at worst, the window closes between 5 and 9.5 s, the button stops speech within 0.3 s, muted opens nothing, and the held turn survives its pause. The JSON says passed true or false with each check.

## If something fails
Send me board-turns.json and the serial log lines starting slate.turn, slate.wake, slate.endpoint, slate.button and slate.echo.
