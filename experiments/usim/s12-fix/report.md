# Stretch S1.2 live-call fix (F5), Dec 1 2026

Branch fix/live-call-s12-latency, head d9485dd, off overnight/new-display 94c8603. Experiment app slate-fix-s12 (fix head plus 4bbab9f), home set to West Lafayette, Indiana. Voice: Liam from blob media speech, converted with ffmpeg to 16 kHz mono 16-bit. One live call per question over the device socket, websocket transport, from this Mac.

Timing: speech end is the end of the last mic frame louder than peak 300. First audio is when the first reply chunk louder than peak 96 would start playing on the device; complete is when the last audible reply chunk would finish. A chunk plays at its arrival or when the previous one ends, whichever is later, all on one clock.

## Gate pass 1 (gate2), 5:58 to 6:00 PM

| Question | First audio | Complete | Delegations | Spoken | Pass |
|---|---|---|---|---|---|
| What is seven plus five? | 1.08 s | 2.37 s | 0 | Seven plus five is twelve. | yes |
| What is the capital of France? | 1.05 s | 1.61 s | 0 | Paris. | yes |
| How many ounces are in a pound? | 1.15 s | 2.14 s | 0 | Sixteen. | yes |
| What is ten times twelve? | 1.11 s | 2.33 s | 0 | That's one hundred twenty. | yes |
| How many days are in a leap year? | 1.13 s | 2.49 s | 0 | Three hundred sixty-six. | yes |
| What day of the week is it today? | 1.12 s | 1.72 s | 0 | It's Tuesday. | yes |
| What time is it right now? (asked 6:00 PM) | 1.23 s | 1.89 s | 0 | Six PM. | yes |

## Gate pass 2 (gate3), 6:14 to 6:16 PM

| Question | First audio | Complete | Delegations | Spoken | Pass |
|---|---|---|---|---|---|
| What is seven plus five? | 1.30 s | 3.12 s | 0 | Seven plus five is twelve. | yes |
| What is the capital of France? | 1.37 s | 1.87 s | 0 | Paris. | yes |
| How many ounces are in a pound? | 0.99 s | 2.47 s | 0 | Sixteen ounces, in a pound. | yes |
| What is ten times twelve? | 1.25 s | 3.21 s | 0 | Ten times twelve is one hundred twenty. | yes |
| How many days are in a leap year? | 1.18 s | 2.89 s | 0 | Three hundred sixty six days. | yes |
| What day of the week is it today? | 1.50 s | 2.16 s | 0 | It's Tuesday. | yes |
| What time is it right now? (asked 6:16 PM) | 1.16 s | 2.72 s | 0 | It's six sixteen PM. | yes |

Before the fix (U3, wip/u-sim-day 5c08c5c): first audio 1.28 to 1.86 s, complete 6.06 to 7.85 s, every question delegated.

## Delegation check (delegate1)

| Question | Delegations | Hermes reply | Spoken | Complete |
|---|---|---|---|---|
| What is the weather in West Lafayette right now? | 1 | It's clear and 46 degrees Fahrenheit in West Lafayette right now. | Checking. It's clear and forty six degrees ... | 11.8 s |
| Remember that my test pin is 8412. | 1 (memory tool) | Saved your test PIN. | Okay, I'll save that. Saved your test PIN. | 10.5 s |
| What is my test pin? (new call) | 1 | Your test PIN is 8412. | Checking. Your test PIN is eight four one two. | 7.4 s |
| Look up who won the most recent Super Bowl. | 1 | The Seattle Seahawks won ... 29 to 13 on February 8, 2026. | Checking. The Seattle Seahawks won ... | 20.4 s |

No delegation errors.

## Discarded runs
- gate1: Modal preempted the experiment container mid-run (17:53:46), so q1 took 4.9 s and q2 and q3 never connected. q4 said "one twenty", which led to the full-words rule in d9485dd. Kept for the record, not counted.
- gate2 q1 attempts 1 and 2: the opening handshake timed out while the redeployed container was still booting (it served from 17:57:42). Attempt 3 is the counted run.
