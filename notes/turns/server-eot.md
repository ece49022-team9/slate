# Server end of turn from our own STT (workstream T)

Measured Dec 1 2026 on the experiment apps slate-turns-exp, slate-turns-exp-stt and slate-turns-exp-tts (Modal profile sudarshan-1, A10). Raw data: .local/sprint3/turns/eot-runs/run1.json, probes in eot-runs/probe-*.json, Modal weight check in stt-heads-check.log. Code: server/slate/voice/endpoint.py, stt.py, session.py; scripts/eot_measure.py and scripts/turn_probe.py reproduce everything.

## What the server now does
- STT runs kyutai/stt-1b-en_fr-candle at 095e38f6. On Modal its model.safetensors has all 131 tensors of the old kyutai/stt-1b-en_fr at 1c34c6b4 bit for bit (zero differing, zero missing), the same Mimi and tokenizer files, plus extra_heads.0-3 (bf16 [6, 2048]). The same clip gives the same text with and without the heads; per-step GPU time did not go up (step 9.96 ms first run with graph capture, step_with_extra_heads 4.74 ms).
- When the caller asks (pauses=True), every 80 ms frame of real audio yields a small item {"step", "pause": [p0..p3]} on the text queue next to the text; p = softmax over the 6 logits, element 0, as Kyutai's server does. Callers that do not ask get exactly the old text-only stream and the old remote call arguments.
- While a turn is recording, VoiceSession sends {"type":"endpoint","turn_id","state":"pending"|"done"} on changes only, never after the device sends end.

## Chosen rule and why
- pending once words have arrived and the pause heads are flowing (no hint at all without heads, so scribe or an old STT changes nothing).
- done when head 2 (the 2 s pause head, Unmute's choice) is at least 0.5 for 2 frames in a row (160 ms) and the transcript does not trail off. Trailing off: a hesitation (uh, um, er), a conjunction, article, preposition or similar function word, a number word or digit without closing punctuation, or a trailing comma, colon, dash or ellipsis.
- pending again when head 2 drops below 0.3 or the transcript starts trailing off again.
- The first 12 frames are ignored: every clip showed a spurious 0.8 to 0.99 spike on frames 3 to 8 (the lead-in before speech).
- STT finalize: the session now flushes with 0.5 s delay + 0.25 s of zeros instead of 0.5 + 1.0.

Why 0.5 x 2 and not Unmute's 0.6 x 1: on these 21 clips both cut the same number of turns early (5), but 0.5 x 2 has a lower p90 (925 vs 1010 ms) and max (990 vs 1070 ms); 2 frames guards against Kyutai's known one-frame spike on spoken digits (issue 152). Head 3 is too slow (median 2.2 s after speech). Heads 0 and 1 cross about 75 ms sooner than head 2 but are high in every 700 ms gap. 0.6 x 2 or 0.7 x 2 cut one fewer turn (4) at a median of 860 to 990 ms and p90 of 1.2 to 1.8 s. Dropping the transcript check saves about 150 ms at the median (580 vs 735) but cuts one more turn (6 vs 5): the transcript lags speech by 0.5 to 0.9 s, so "What is seven plus five?" waits for "five?" to arrive while the head is already high on "plus". That is the price of the dangling-number guard and I kept it.

## Method
- 15 scripts in 9 voices (Bella, Brian, Lily, Charlie, Sarah, Daniel, Jessica, Roger, River), made with `blob media speech`. 5 complete sentences, 4 questions, 6 sentences said in two parts (part one ending in "..."), each joined with 700 ms and with 1200 ms of silence: 21 clips. Each part trimmed at 35 dB under its peak, scaled by -16 dB to the board's speech level, 0.5 s lead, 2 s of silence after, and the real board room noise (.local/sprint3/board-capture/board_noise.wav, about -51 dBFS) under all of it.
- Fed through slate-turns-exp-stt with the production client (moshi_stream) from this Mac in real time, 20 ms frames, after a warm-up call. Times are arrival times at the Mac, which is farther from Modal than the cloud app, so the server's own view is a little earlier.
- End of speech is the energy end of the last part. Device behaviour is simulated with the turn machine twin (server/slate/turns.py: 300 ms quiet after done, 2 s while pending, 800 ms with no hint) fed the clip's 20 ms levels and the hints at arrival + 60 ms, against today's firmware endpointer (server/slate/wake.py Endpointer, 900 ms).
- Finalize: each clip cut where the hinted device would send end (or the full clip if it never ended), streamed again, end sent, time from end to the last item, for flush 1.0, 0.25 and 0 s.

## Results
Columns: head crossings are ms after end of speech of the last rise of each head to 0.6 (lead spike excluded); "h2 peak in gap" is the highest head 2 value that arrived during the mid-sentence silence; "done hint" is ms after end of speech that the rule above first said done; "false done" counts done hints during speech or gaps; the three device columns are end-of-turn latency in ms after end of speech, or "cut" when the device would end the turn inside the gap; finalize is ms from end to final transcript.

| clip | kind | voice | gap ms | transcript | h0>=.6 | h1>=.6 | h2>=.6 | h3>=.6 | h2 peak in gap | done hint | false done | firmware today | machine, no hint | machine + hints | finalize 1.0 s | 0.25 s | 0 s |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| c01 | complete | Bella | - | Tell me the weather for tomorrow morning. | 337 | 337 | 468 | 1748 | - | 468 | 0 | 880 | 580 | 540 | 661 | 490 | 359 |
| c02 | complete | Brian | - | Set a timer for 10 minutes. | 705 | 705 | 1403 | 2332 | - | 807 | 0 | 850 | 570 | 870 | 585 | 445 | 362 |
| c03 | complete | Lily | - | Remind me to call my sister when I get home. | 584 | 584 | 913 | 2413 | - | 669 | 0 | 890 | 780 | 740 | 596 | 509 | 416 |
| c04 | complete | Charlie | - | Turn the living room lights off. | 345 | 345 | 1055 | 2205 | - | 444 | 0 | 600 | 460 | 520 | 622 | 441 | 412 |
| c05 | complete | Sarah | - | add milk and eggs to my shopping list. | 634 | 634 | 1365 | 2276 | - | 737 | 0 | 1090 | 730 | 810 | 632 | 469 | 356 |
| q01 | question | Daniel | - | What time does the pharmacy close today? | 362 | 362 | 477 | 1720 | - | 274 | 0 | 850 | 720 | 340 | 654 | 471 | 430 |
| q02 | question | Jessica | - | How far is it from here to Chicago? | 629 | 629 | 629 | 1766 | - | 661 | 0 | 1080 | 810 | 730 | 617 | 468 | 456 |
| q03 | question | Roger | - | Can you read me my next calendar event? | 571 | 571 | 646 | 2112 | - | 473 | 0 | 1230 | 700 | 540 | 632 | 531 | 438 |
| q04 | question | River | - | What is seven plus five? | 487 | 487 | 487 | 2336 | - | 924 | 0 | 780 | 670 | 990 | 645 | 511 | 374 |
| p01-700 | pause | Bella | 700 | Remind me to buy coffee beans on the way home. | 551 | 551 | 551 | 2335 | 0.14 | 551 | 0 | 800 | cut at 2.32 s | 630 | 575 | 422 | 427 |
| p01-1200 | pause | Bella | 1200 | Remind me to buy coffee beans on the way home. | 650 | 650 | 650 | 2301 | 0.99 | 543 | 1 | cut at 2.42 s | cut at 2.32 s | 610 | 628 | 448 | 364 |
| p02-700 | pause | Brian | 700 | Send a message to Alex and tell him I'm running late. | 397 | 397 | 397 | 1561 | 0.20 | 397 | 1 | 1630 | 480 | 460 | 591 | 441 | 341 |
| p02-1200 | pause | Brian | 1200 | Send a message to Alex and tell him I'm running late. | 428 | 428 | 428 | 1781 | 1.00 | 521 | 1 | cut at 3.28 s | cut at 3.18 s | cut at 3.22 s | 573 | 456 | 450 |
| p03-700 | pause | Lily | 700 | Set an alarm for 6.30 tomorrow. | 646 | 646 | 875 | 1769 | 0.60 | 784 | 1 | 1690 | 760 | 860 | 595 | 459 | 378 |
| p03-1200 | pause | Lily | 1200 | Set an alarm for... 6.30 tomorrow. | 597 | 597 | 954 | 2289 | 0.99 | 814 | 1 | 870 | cut at 2.68 s | cut at 2.78 s | 586 | 473 | 517 |
| p04-700 | pause | Daniel | 700 | I want to know. How long it takes to boil an egg? | 503 | 419 | 945 | 2303 | 0.49 | 811 | 1 | 700 | cut at 2.94 s | 880 | 548 | 389 | 377 |
| p04-1200 | pause | Daniel | 1200 | I want to know. How long it takes to boil an egg? | 589 | 520 | 1113 | 2254 | 0.94 | 719 | 1 | cut at 3.12 s | cut at 2.92 s | cut at 3.16 s | 635 | 486 | 362 |
| p05-700 | pause | Jessica | 700 | The thing is, I can't find my keys. | 733 | 733 | 1004 | 2276 | 0.24 | 905 | 1 | 1260 | cut at 1.98 s | 970 | 616 | 443 | 382 |
| p05-1200 | pause | Jessica | 1200 | The thing is, I can't find my keys. | 640 | 776 | 1075 | - | 0.99 | 958 | 1 | cut at 2.22 s | cut at 1.98 s | cut at 2.30 s | 595 | 435 | 433 |
| p06-700 | pause | Roger | 700 | call my mom and tell her I'll be late. | 519 | 519 | 826 | 2365 | 0.35 | 792 | 0 | 740 | 610 | 870 | 644 | 418 | 368 |
| p06-1200 | pause | Roger | 1200 | Call my mom. And tell her I'll be late. | 531 | 531 | 1240 | - | 0.82 | 700 | 1 | 750 | cut at 2.18 s | cut at 2.28 s | 571 | 475 | 406 |

Summary, ms after end of speech (cut = turn ended inside a mid-sentence pause, of 21):

| device | median | p90 | max | cut |
|---|---|---|---|---|
| today's firmware endpointer (900 ms) | 870 | 1408 | 1690 | 4 |
| turn machine, no hint (800 ms) | 685 | 778 | 810 | 9 |
| turn machine + server hints | 735 | 925 | 990 | 5 |

- Complete sentences and questions (9): done hint at median 661 ms, p90 830, max 924 ms after end of speech. Head 2 alone crosses 0.6 at median 646 ms.
- 700 ms pauses: hints keep all 6 open (the turn machine alone cuts 4 of 6). A done arrived inside the gap in 2 of 6 (730 and 782 ms into it), each too late to end the turn before speech resumed.
- 1200 ms pauses: head 2 reaches 0.82 to 1.0 in every one; 5 of 6 are cut (done arrives 776 to 871 ms into the gap); "pending" saved p01. Today's firmware cuts 4 of 6, the bare turn machine 6 of 6. Part one was synthesized alone, so it ends with falling, final-sounding intonation; and Kyutai holds back a trailing "and" until the next word (p02: " and" arrived 1.5 s after it was said), so the transcript guard cannot see it. Real hesitations may score lower. Holding the button already bypasses this (2 s through pauses).
- Finalize (21 clips, same transcripts in every clip at all three flushes): 1.0 s flush median 616 ms (max 661), 0.25 s median 459 (max 531), 0 s median 382 (max 517). Kept 0.25 s as margin; 0 s (what Unmute does) is a further 77 ms if a larger set agrees.
- End to final transcript, before vs after: today about 870 + 616 = 1.49 s from end of speech to final transcript at the median; with hints and the 0.25 s flush about 735 + 459 = 1.19 s.

## Probe through the deployed experiment app
scripts/turn_probe.py against https://sudarshan-1--slate-turns-exp-slate-serve.us-east.modal.run, clip q02 ("How far is it from here to Chicago?", Jessica), origin button, device turn machine fed by the real endpoint frames, live agent (Hermes, login copied read-only, deleted after):
- pending at -1198 ms (first word), done at +484 ms, end sent at +491 ms, final transcript at +750 ms (STT tail decode 155 ms), first reply audio at +3477 ms, final reply at +5529 ms.
- Reply "What city are you starting from?" arrived with "expects_reply": true.
- Server marks from turn start: stt_first_text 1285, endpoint_pending 1285, endpoint_done 2966, end_requested 3020, stt_completed 3235, agent_completed 5605, tts_first_audio 5965.
- Logs: "Turn probe111f976d90e5 started ... from button", "endpoint done: head 0.88", "ended turn ... after endpoint hint done", "answered with a question".
- A follow_up probe of a synthesized "Hmm." was heard as empty and cancelled quietly ("Nothing was heard", no reply, no audio). The one-word filler path ("Hmm.", "Uh, okay.", "Mm-hmm") is covered by unit tests.
- The first probe hit a cold STT container: all audio was decoded after end (tail_decode 1.8 s), so no hint reached the device and it ended on the plain 800 ms rule. The session already warms STT on connect; a device that talks within seconds of connecting gets no hints for that turn.

## Left open
- More real speech, especially real mid-sentence hesitations from people, before trusting 1.2 s pauses; the board's own captures would be better than TTS.
- Flush 0 s gave identical transcripts on all 21 clips; move to it after a larger check.
- The device ends 300 ms after done; done itself arrives 0.4 to 0.9 s after speech, so most of the remaining latency is the model's 0.5 s text delay. Sending the device a "likely done" earlier (head 1) and committing on head 2 is the next step if more speed is wanted.
