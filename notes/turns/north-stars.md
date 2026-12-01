# Turn-taking north stars

Research for the Slate turn-taking state machine: wake, follow-up listening without the wake word, end-of-turn detection, buttons, and how the device avoids hearing itself. Every claim links to its source. Where a vendor publishes no number, this file says so instead of guessing.

Researched 2026-12-01.

## Two facts about Slate that shape everything below

- The server already runs `kyutai/stt-1b-en_fr` (`server/slate/voice/stt.py`, `MODEL = "kyutai/stt-1b-en_fr"`). That model family ships a semantic end-of-turn signal (pause prediction heads), covered in the Kyutai section. It is the cheapest semantic signal Slate can get.
- Today's endpointer (`firmware/main/wake_logic.h` `ENDPOINT_DEFAULTS`, mirrored in `server/slate/wake.py`) works on 10 ms hops: 250 ms grace, 250 ms of speech needed, 900 ms of trailing silence to finish, 6 s with no speech to abandon, 20 s hard cap. It is energy only.

---

## 1. Apple Siri

**End of turn.** Apple publishes no silence timeout. The only user control is Accessibility > Siri > Siri Pause Time with Default, Longer and Longest ([Apple Support](https://support.apple.com/guide/iphone/change-siri-accessibility-settings-iphaff1d606/ios); added in iOS 16 per [MacRumors](https://www.macrumors.com/how-to/make-siri-wait-longer-finish-speaking/)). Holding the side button keeps Siri listening until release, which is Apple's own escape from endpointing ([MacRumors](https://www.macrumors.com/how-to/make-siri-listen-for-longer/)).

**Follow-up.** Since iOS 17 Siri accepts back-to-back requests without being reactivated ([MacRumors iOS 17 guide](https://www.macrumors.com/guide/ios-17-siri-spotlight/), [9to5Mac](https://9to5mac.com/2023/06/05/siri-no-longer-requires-hey-command/)). Apple does not publish how long it listens. The cue is the Siri glow staying on screen after the answer ([Christian Boyce](https://christianboyce.com/how-to-make-siri-stop-listening-on-your-iphone-and-ipad/)). Apple's research on keyword-free follow-ups uses an LLM over the ASR text of the follow-up plus the first query to decide if speech is aimed at the device, reporting 20 to 40% fewer false alarms at 10% false rejects and a best case of 14.9% false reject at 1.8% false accept ([Apple ML Research](https://machinelearning.apple.com/research/device-directed), [arXiv 2411.00023](https://arxiv.org/abs/2411.00023)). The paper gives no window length.

**Self-hearing.** Siri can be interrupted by voice by default. Apple offers "Require Siri for Interruptions" for people whose VoiceOver speech would otherwise interrupt it ([Apple Support](https://support.apple.com/guide/iphone/change-siri-accessibility-settings-iphaff1d606/ios)), which implies full-duplex listening with echo cancellation on the phone.

**Latency.** Not published.

**Replicable on Slate.** Hold-to-talk that bypasses endpointing. A visible "still listening" state after the reply. A server-side directedness check on the follow-up transcript (Apple's idea, shrunk to a prompt or rule on the transcript plus the previous turn). Voice barge-in is not replicable without AEC.

## 2. Amazon Alexa Follow-Up Mode

**End of turn.** Alexa's endpointer combines an acoustic LSTM, an LSTM over the ASR 1-best hypothesis, and ASR pause duration features. Lower and upper pause bounds act as safeguards, and inside them the end-point fires as soon as the combined score passes a tuned threshold ([Amazon Science paper](https://www.amazon.science/publications/combining-acoustic-embeddings-and-decoding-features-for-end-of-utterance-detection-in-real-time-far-field-speech-recognition-systems), [blog](https://www.amazon.science/blog/alexa-scientists-address-challenges-of-end-pointing)). The bound values are not published.

**Follow-up window.** Alexa keeps listening "for up to five seconds" after the response, shown by the blue ring staying lit; when the blue light fades the device is back to wake-word-only ([The Verge](https://www.theverge.com/2018/3/9/17101330/amazon-alexa-follow-up-mode-back-to-back-requests), [TechCrunch](https://techcrunch.com/2018/03/10/now-you-can-have-a-conversation-with-alexa-without-screaming-hey-alexa-for-every-request/)). It closes early on "stop", "thank you", "cancel" or "go to sleep", and does not open while music or audiobooks play ([Engadget](https://www.engadget.com/2018-03-10-amazon-alexa-follow-up-mode.html), [Android Police](https://www.androidpolice.com/2018/03/13/alexa-gets-follow-mode-listen-consecutive-requests-enables-calling-messaging-tablets/)). Alexa only acts on the follow-up if it is "confident you're speaking to her" ([TechCrunch quoting Amazon](https://techcrunch.com/2018/03/10/now-you-can-have-a-conversation-with-alexa-without-screaming-hey-alexa-for-every-request/)). That confidence comes from a device-directed speech model using acoustic features plus ASR decoder features; combined it reached about 5% equal error rate against 9% for the best single feature set ([Amazon Science](https://www.amazon.science/blog/alexa-do-i-need-to-use-your-wake-word-how-about-now)), later improved 14% by adding semantic lexical features ([Amazon Science](https://www.amazon.science/blog/how-alexa-knows-when-youre-talking-to-her)). Today the cue is described as "whenever you see the visual indicator", and Alexa+ turns Follow Up Mode on by default ([Amazon help](https://www.amazon.com/gp/help/customer/display.html?nodeId=T9HzhoGwqM0QwYOe64)).

**Self-hearing.** Echo devices interrupt on the wake word. Wake-word-free interruption exists only on Echo Show models when you are in camera view and facing the screen ([Amazon help](https://www.amazon.com/gp/help/customer/display.html?nodeId=T9HzhoGwqM0QwYOe64), [Amazon help](https://www.amazon.com/gp/help/customer/display.html?nodeId=GX7EJ9WHEPYBV94J)). So even Amazon, with multi-mic arrays and AEC, does not allow plain voice barge-in without a second signal.

**Replicable on Slate.** A 5 s window with a strong visual cue that visibly ends. Close phrases. No follow-up during media. A transcript-level directedness check on the server. Wake word, not plain voice, as the interruption trigger.

## 3. Google Assistant Continued Conversation

**Follow-up window.** On speakers and displays Assistant "listens for about 8 seconds"; the cue is moving lights on speakers or a white circle top left on Smart Displays ([Google Assistant Help](https://support.google.com/assistant/answer/9249169?hl=en), [Google Nest Help](https://support.google.com/googlenest/answer/7685981?co=GENIE.Platform%3DAndroid&hl=en-AU)). On Pixel phones it is about 10 seconds, and the phone uses speech plus gyroscope, acceleration and rotation sensors to judge whether you are still talking to it; putting the phone down ends it ([Google Assistant Help](https://support.google.com/assistant/answer/10004407?hl=en)). Close phrases: "Thanks", "Thank you", "Stop listening", "I'm done", "We're done"; it also ends if you talk to someone else or stop talking; it is disabled during calls and alarms ([Google Assistant Help](https://support.google.com/assistant/answer/9249169?hl=en)). At launch, after 8 s the wake word was required again ([BleepingComputer](https://www.bleepingcomputer.com/news/google/continued-conversation-now-available-in-google-assistant-heres-how-to-enable/)).

**End of turn.** Google's published endpointer work trains an LSTM end-of-query detector that uses cues like filler sounds and speaking rate rather than a fixed VAD silence, gaining "around 100 ms" latency at equal accuracy ([Interspeech 2017](https://www.isca-archive.org/interspeech_2017/shannon17_interspeech.pdf)). Production silence values are not published.

**Self-hearing.** Not documented for Continued Conversation.

**Replicable on Slate.** The 8 s figure as an upper bound for the window. The close phrases. The rule that the window ends if the person stops talking.

## 4. OpenAI Realtime API turn detection

**server_vad.** `threshold` defaults to 0.5, `prefix_padding_ms` to 300, `silence_duration_ms` to 500 ([openai-python types](https://github.com/openai/openai-python/blob/main/src/openai/types/realtime/realtime_audio_input_turn_detection_param.py)). The docs warn shorter silence "may jump in on short pauses" (same file). `idle_timeout_ms` is optional and triggers a model response after a long user silence (same file). Events are `input_audio_buffer.speech_started` and `speech_stopped` ([OpenAI VAD guide](https://developers.openai.com/api/docs/guides/realtime-vad)).

**semantic_vad.** A turn detection model scores whether the user is done and sets the timeout from that probability; trailing "uhhm" scores low and waits longer ([docs.rs mirror of the API spec](https://docs.rs/openai-openapi-types/latest/openai_openapi_types/realtime_session_create_request/struct.TurnDetection.html)). `eagerness` is `low`, `medium`, `high` or `auto` (= medium), with max timeouts of 8 s, 4 s and 2 s ([openai-python types](https://github.com/openai/openai-python/blob/main/src/openai/types/realtime/realtime_audio_input_turn_detection_param.py)).

**Self-hearing.** `interrupt_response` lets detected speech cut the model off. server_vad is energy only, so backchannels like "uh huh" trip interruptions even at threshold 0.8 ([LiveKit community thread](https://community.livekit.io/t/gpt-realtime-2-livekit-vad-does-not-work-well/1072)). Echo removal is the client's job.

**Replicable on Slate.** The parameter shape (threshold, pre-roll, silence) maps directly onto Slate's endpointer. The eagerness caps (2, 4, 8 s) are a sane ceiling ladder for "transcript says not done".

## 5. LiveKit turn detector

**Models.** The original 2024 model was a 135M SmolLM v2 text classifier over the last four turns, about 50 ms on CPU, with 85% fewer unintended interruptions than VAD alone ([LiveKit blog](https://livekit.com/blog/using-a-transformer-to-improve-end-of-turn-detection), [summary](https://aitanyan.com/wiki/sources/livekit-eou-turn-detection/)). The current open-weights text model is fine-tuned from Qwen2.5-0.5B-Instruct, int8 ONNX, CPU only, under 500 MB RAM, context capped at 128 tokens and 6 turns; English true negative rate 87.0% ([Hugging Face](https://huggingface.co/livekit/turn-detector)). The docs give it 396 MB on disk and about 50 to 160 ms per turn on CPU, and mark it deprecated in favor of the multimodal model ([LiveKit docs](https://docs.livekit.io/agents/logic/turns/turn-detector/)). The multimodal v1 hears the user's audio plus the agent's last message; v1-mini is the open-weight CPU version at about 310 to 340 MB per loaded copy; if no prediction arrives within about a second the turn is committed anyway (same docs).

**Endpointing defaults.** `min_delay` 0.5 s and `max_delay` 3.0 s; with the multimodal detector 0.3 s and 2.5 s; a `dynamic` mode learns the delay from the session's pause history (EMA, alpha 0.9) ([turn handling reference](https://docs.livekit.io/reference/agents/turn-handling-options/), [JS reference](https://docs.livekit.io/reference/agents-js/interfaces/agents.voice.EndpointingOptions.html)). In VAD mode `min_delay` acts like max(VAD silence, minDelay); in STT mode it adds to the STT provider's own endpointing (JS reference). The detector's high confidence picks the short delay, low confidence the long one ([LiveKit KB](https://kb.livekit.io/articles/6569137565-how-does-end-of-utterance-detection-work-in-conversations)).

**Interruption.** Defaults: interruptions need 0.5 s of speech, a 2.0 s false-interruption timeout, and the agent resumes its speech after a false interruption ([turn handling reference](https://docs.livekit.io/reference/agents/turn-handling-options/)). Silero VAD in LiveKit defaults to 0.55 s min silence, 0.5 s prefix padding, 0.5 activation ([plugin reference](https://docs.livekit.io/reference/python/livekit/plugins/silero/index.html)).

**Latency.** v1 reaches 9.9% false cut-offs at a 300 ms latency budget and 4.5% at 600 ms; 295 ms mean latency at a 10% false cut-off target ([LiveKit blog](https://livekit.com/blog/solving-end-of-turn-detection)). The public leaderboard at 300 ms: LiveKit v1.1 13.2%, Deepgram Flux 22.3%, SmartTurn v3.2 46.9%, plain VAD 79.3% false cut-offs ([EOT leaderboard](https://livekit.com/benchmarks/eot-bench)).

**Replicable on Slate.** The two-delay model (short when the detector says done, long when it says not done) is the core pattern to copy. The text model can run on Modal CPU next to the agent. "Resume after false interruption" is worth copying if voice barge-in ever ships.

## 6. Pipecat Smart Turn

**v2.** wav2vec2 encoder plus linear head, 94.8M params, 360 MB, about 12 ms for 8 s of audio on an L40S GPU ([Hugging Face](https://huggingface.co/pipecat-ai/smart-turn-v2), [Daily blog](https://www.daily.co/blog/smart-turn-v2-faster-inference-and-13-new-languages-for-voice-ai/)).

**v3.** Whisper Tiny encoder plus linear head, about 8M params, 8 MB int8 ONNX ([Hugging Face](https://huggingface.co/pipecat-ai/smart-turn-v3)). Audio only, up to 8 s of 16 kHz input. CPU inference: 12.6 ms on c7a.2xlarge, 17.7 ms on a 6-core Modal CPU, 59.8 ms on c8g.medium, 94.8 ms on t3.medium; English accuracy 94.31% with 2.64% false positives ([Daily blog](https://www.daily.co/blog/announcing-smart-turn-v3-with-cpu-inference-in-just-12ms/)). It ranks 9th at the 300 ms budget on LiveKit's leaderboard, 46.9% false cut-offs ([EOT leaderboard](https://livekit.com/benchmarks/eot-bench)).

**Defaults.** Pipecat's VAD defaults to confidence 0.7, start 0.2 s, stop 0.2 s ([vad_analyzer.py](https://github.com/pipecat-ai/pipecat/blob/main/src/pipecat/audio/vad/vad_analyzer.py)). Smart Turn's own `stop_secs` is 3.0 s, `pre_speech_ms` 500, `max_duration_secs` 8 ([base_smart_turn.py](https://github.com/pipecat-ai/pipecat/blob/main/src/pipecat/audio/turn/smart_turn/base_smart_turn.py), [Pipecat docs](https://docs.pipecat.ai/api-reference/server/utilities/turn-detection/smart-turn-overview)). Flow: a 0.2 s VAD pause triggers the model on the last 8 s of the turn; "incomplete" plus 3 s of silence forces the turn closed anyway (Pipecat docs). If the user resumes, rerun on the whole turn ([GitHub](https://github.com/pipecat-ai/smart-turn)).

**Replicable on Slate.** Fully, on the server: Slate already uploads the audio, and 17.7 ms on Modal CPU is negligible. Too big for the ESP32-S3 (Whisper encoder).

## 7. Deepgram Flux

**Signal.** STT model with built-in turn detection. `eot_threshold` 0.7 (range 0.5 to 1.0), `eager_eot_threshold` unset (0.3 to 0.9, enables eager events), `eot_timeout_ms` 5000 (500 to 60000) as the silence backstop that fires regardless of confidence and resets on new speech ([Flux configuration](https://developers.deepgram.com/docs/flux/configuration)).

**Events.** StartOfTurn, EagerEndOfTurn, TurnResumed, EndOfTurn. TurnResumed can only follow EagerEndOfTurn, and the EndOfTurn transcript always equals the preceding EagerEndOfTurn transcript ([Flux state machine](https://developers.deepgram.com/docs/flux/state)). Setting `eot_threshold=1.0` plus `ForceEndTurn` lets you drive turns yourself ([bring your own turn detection](https://developers.deepgram.com/docs/flux/own-turn-detection)).

**Latency.** About 260 ms end-of-turn detection ([Flux quickstart](https://developers.deepgram.com/docs/flux/quickstart), [Speech Technology](https://www.speechtechmag.com/Articles/ReadArticle.aspx?ArticleID=171756)). Eager mode trims "the last 100-200ms" at the cost of 50 to 70% more LLM calls ([Eager EOT guide](https://developers.deepgram.com/docs/flux/voice-agent-eager-eot)).

**Self-hearing.** Not handled by Flux; it advertises "built-in barge-in handling", meaning StartOfTurn during agent speech, which still needs clean (echo-free) audio ([quickstart](https://developers.deepgram.com/docs/flux/quickstart)).

**Replicable on Slate.** The event vocabulary is the right internal API for Slate's server even with Kyutai: emit EagerEndOfTurn to start the LLM early, TurnResumed to cancel, EndOfTurn to commit.

## 8. AssemblyAI Universal-Streaming end of turn

**Parameters.** `min_end_of_turn_silence_when_confident` is deprecated and renamed `min_turn_silence` ([Python SDK](https://github.com/AssemblyAI/assemblyai-python-sdk/blob/master/assemblyai/streaming/v3/models.py), [LiveKit inference reference](https://docs.livekit.io/reference/python/livekit/agents/inference/stt.html)). Legacy Universal-Streaming defaults were `end_of_turn_confidence_threshold` 0.4, `min_end_of_turn_silence_when_confident` 400 ms, `max_turn_silence` 1280 ms, per a third-party plugin doc since AssemblyAI's own page no longer lists them ([Siphon docs](https://siphon.blackdwarf.in/docs/plugins/stt/assemblyai)). Current defaults by `mode`: `min_turn_silence` 128 ms (min_latency, balanced) or 512 ms (max_accuracy); `max_turn_silence` 640, 1280 or 2560 ms ([AssemblyAI turn detection](https://www.assemblyai.com/docs/streaming/turn-detection)).

**Signal.** After `min_turn_silence`, the model reads the transcript so far; if complete the turn ends, otherwise it stays open until `max_turn_silence`. Turns ending in an unfinished entity such as a phone number stay open ("entity-aware endpointing") (same page).

**Latency.** In balanced mode, entity-aware endpointing leaves median latency unchanged while the 90th percentile rises from 0.83 s to 1.64 s (same page). AssemblyAI claims final transcripts 86 ms after speech stops and cites a 307 ms median on Pipecat's benchmark for the previous model ([AssemblyAI blog](https://www.assemblyai.com/blog/voice-agent-turn-detection)).

**Replicable on Slate.** The two-silence model (short silence to check, long silence to force) with a text check in between. The "entity in progress stays open" rule is cheap to approximate on Slate's transcript (trailing digits, "and", "the", "um").

## 9. Kyutai Unmute and Kyutai STT

**Signal.** `kyutai/stt-1b-en_fr` predicts, alongside text, the probability that the user is done talking; the delay adapts to content and intonation ([Kyutai STT](https://kyutai.org/stt/)). The model has several heads, each predicting a pause of 0.5, 1.0, 2.0 or 3.0 s; Unmute uses head index 2 (2.0 s) ([DSM script](https://github.com/kyutai-labs/delayed-streams-modeling/blob/main/scripts/stt_from_mic_rust_server.py)). The PyTorch path reads them with `lm_gen.step_with_extra_heads(...)` and Kyutai's script switches to the `kyutai/stt-1b-en_fr-candle` checkpoint when VAD is requested ([stt_from_file_pytorch.py](https://github.com/kyutai-labs/delayed-streams-modeling/blob/main/scripts/stt_from_file_pytorch.py)); the MLX weights lacked the heads ([issue 90](https://github.com/kyutai-labs/delayed-streams-modeling/issues/90)). Slate must check its checkpoint has them.

**Unmute's rules** ([unmute_handler.py](https://github.com/kyutai-labs/unmute/blob/main/unmute/unmute_handler.py), [speech_to_text.py](https://github.com/kyutai-labs/unmute/blob/main/unmute/stt/speech_to_text.py)):
- End of turn when the smoothed head-2 value passes 0.6; the first steps are ignored because the prediction is noisy at start.
- Then flush: send `delay_sec` of zeros so the STT emits its last 500 ms of words; at about 4x real time this costs about 125 ms instead of 500 ms ([Kyutai STT](https://kyutai.org/stt/)).
- `USER_SILENCE_TIMEOUT = 7.0` s injects a silence marker so the LLM can prompt the user.
- While the bot speaks, a pause value under 0.4 counts as an interruption, but only after the first 3 s (`UNINTERRUPTIBLE_BY_VAD_TIME_SEC`) because browser echo cancellation "takes a while to kick in" and the ASR otherwise hears the TTS.

**Known failure.** Spoken single digits can be read as silence and spike the pause value past 0.6, cutting users off mid-number ([issue 152](https://github.com/kyutai-labs/delayed-streams-modeling/issues/152)).

**Latency.** STT delay 500 ms for the 1B model ([Kyutai STT](https://kyutai.org/stt/)); Unmute says total response latency is "below a second" ([Kyutai Unmute](https://kyutai.org/unmute/)).

**Self-hearing.** Relies on browser AEC plus the 3 s guard above.

**Replicable on Slate.** Directly. Same model, same server. This is the first semantic signal to wire.

## 10. Silero VAD and the ESP32-S3 alternatives

**Silero.** About 2 MB JIT, under 1 ms per 30+ ms chunk on one CPU thread, 8 or 16 kHz ([GitHub](https://github.com/snakers4/silero-vad/)). Windows are 512 samples (32 ms) at 16 kHz. `get_speech_timestamps` defaults: threshold 0.5, min speech 250 ms, min silence 100 ms, speech pad 30 ms; `VADIterator`: threshold 0.5, min silence 100 ms, speech pad 30 ms ([utils_vad.py](https://github.com/snakers4/silero-vad/blob/master/src/silero_vad/utils_vad.py)). v6.2 is about 309K params, 1.2 MB in F32 ([speech.cpp port notes](https://github.com/nyosegawa/speech.cpp/blob/main/docs/models/silero-vad.md)). Frameworks raise min silence a lot: LiveKit 0.55 s, xiaozhi-server 1000 ms ([xiaozhi-server silero.py](https://github.com/xinnan-tech/xiaozhi-esp32-server/blob/559d47a2/main/xiaozhi-server/core/providers/vad/silero.py)).

**On the ESP32-S3.** No maintained Silero port turned up. Projects that pair an S3 with Silero run Silero on the server ([xiaozhi-server](https://github.com/xinnan-tech/xiaozhi-esp32-server/blob/559d47a2/main/xiaozhi-server/core/providers/vad/silero.py)). On-device options:
- ESP-SR VADNet (`vadnet1_medium`), trained on about 15,000 hours, runs inside the AFE; defaults `vad_min_speech_ms` 128, `vad_min_noise_ms` 1000, `vad_delay_ms` 128 ([ESP-SR VADNet](https://docs.espressif.com/projects/esp-sr/en/latest/esp32s3/vadnet/README.html)). ESP-SR's default VAD choice in Kconfig is WebRTC ([Kconfig.projbuild](https://github.com/espressif/esp-sr/blob/master/Kconfig.projbuild)).
- microWakeWord's VAD model, which Slate's wake stack can already run: 34 KB tflite, 16.8 KB tensor arena, cutoff 0.5, window 5 ([vad.json](https://github.com/esphome/micro-wake-word-models/blob/main/models/v2/vad.json)). ESPHome uses it to suppress wake false triggers from non-speech, averaging over the window ([ESPHome PR 7164](https://github.com/esphome/esphome/pull/7164), [PR 7032](https://github.com/esphome/esphome/pull/7032)).

**Replicable on Slate.** Keep endpointing on the server (Kyutai heads plus Silero or energy), and use a small on-device VAD only to decide when to open the uplink and when the follow-up window saw speech.

## 11. Muse Gadget SDK (facebookincubator/muse-gadget-sdk)

Read from the repo at commit `14aa2e1` (2026-12-01). The README itself does not describe turn-taking ([README](https://github.com/facebookincubator/muse-gadget-sdk)); the code does.

**Wake state machine** ([muse_wakeword.h](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse_wakeword/include/muse_wakeword.h), [muse_wakeword_core.c](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse_wakeword/muse_wakeword_core.c)):
- States: IDLE, ARMED (wake heard, waiting for speech), CAPTURING (synthetic button hold), CAPTURING_PTT (the real button took over).
- Ticks every 20 ms chunk. A turn is only opened once speech actually starts, so a wake with no speech uploads nothing.
- Defaults: 2.5 s no speech after wake cancels ("the main false-trigger defence"), 700 ms trailing silence ends the turn, 15 s hard cap ([Kconfig](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse_wakeword/Kconfig)).
- End of turn is energy only: a chunk is voiced at RMS 512, about -36 dBFS.
- A real button press beats everything: it cancels an ARMED wake, converts a running hands-free capture into a held-button capture, and its release ends it.
- Wake uses microWakeWord's detector on an ExecuTorch ESP-NN model: 1.2 ms inference per 30 ms, 8 to 9% of one core including the front end, 14 KB internal RAM ([muse_wakeword README](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse_wakeword/README.md)).

**No follow-up window.** Nothing in the ESP32 code re-arms listening after a reply; every turn needs the wake word or the button.

**Button timings** ([main/voice.c](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/main/voice.c), [muse_voice.c](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse/muse_voice.c)): a press counts as talk after 250 ms held, 250 ms release tail so the last word is not clipped, minimum capture 300 ms, 15 s max, 360 to 400 ms pre-roll.

**Self-hearing, three layers:**
1. Wake words are discarded and pre-roll cleared while reply audio plays, "so Muse never triggers on its own voice"; a wake still waiting for speech is cancelled when playback starts ([muse_wakeword_glue.h](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse/muse_wakeword_glue.h)).
2. Button barge-in: at touch-down the reply goes quiet (audio kept) so the press's pre-roll does not record it, "the barge-in echo rule" ([muse_input.c](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse/muse_input.c)).
3. Live calls default to half duplex: the mic is shut while Muse is audibly talking, with 80 to 120 ms speaker lag and a 300 ms tail after its voice stops; silent keepalive frames under -42 dBFS peak do not hold the mic shut ([voice.c](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/main/voice.c), [muse_voice_call_core.h](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse/muse_voice_call_core.h)). Full duplex only where an XMOS chip confirms echo cancellation ([Kconfig](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse/Kconfig)).

**Opt-in software AEC on ESP32-S3** ([software-aec.md](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/docs/software-aec.md), [muse_aec.c](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse/muse_aec.c)):
- ESP-SR `AEC_MODE_FD_HIGH_PERF`, 1 mic, 1 ref, filter length 4, 16 kHz, 512-sample frames.
- Reference is the PCM just written to the speaker, delayed by a per-board ring (2 chunks = 40 ms on a Waveshare 2.06 watch that measured about 50 ms).
- During playback, cleaned frames under -55 dBFS are sent as silence; louder frames pass so the user can interrupt.
- Falls back to half duplex if AEC fails to start. Off by default.
- One-watch bench: about 8.5 KB extra internal RAM; echo went from -32 to -48 dBFS raw to -81 to -100 dBFS cleaned; near-end speech -29 to -31 dBFS; two voice interruptions in one call worked. The doc calls these sparse samples, not a controlled ERLE test, and lists a validation checklist before enabling (long silent reply must not self-interrupt; two interruptions per call; volume sweep; battery).

**Replicable on Slate.** Nearly all of it. This is the closest existing design to Slate's hardware.

## 12. Espressif ESP-SR AFE and AEC on the ESP32-S3

**AFE cost on S3** ([ESP-SR benchmark](https://docs.espressif.com/projects/esp-sr/en/latest/esp32s3/benchmark/README.html)). MR means one mic plus one playback reference channel.

| Config | Internal RAM | PSRAM | Feed CPU | Fetch CPU |
|---|---|---|---|---|
| MR, SR, LOW_COST (AEC, VADNet, WakeNet) | 60.1 KB | 739.7 KB | 8.8% | 9.8% |
| MR, FD, LOW_COST | 60.2 KB | 777.7 KB | 12.1% | 9.8% |
| MR, FD, HIGH_PERF | 49.2 KB | 813.8 KB | 12.5% | 9.8% |
| MR, VC, LOW_COST (adds nsnet2) | 48.7 KB | 819.7 KB | 30.6% | 4.7% |

CPU is percent of one core. These totals include VADNet and WakeNet, which Slate would not use (it has microWakeWord).

**Standalone AEC** ([ESP-SR AEC](https://docs.espressif.com/projects/esp-sr/en/latest/esp32s3/acoustic_echo_cancellation/README.html)). Modes SR (linear only), FD (linear plus nonlinear processing, for full-duplex dialogue), VOIP. Espressif recommends `AEC_MODE_FD_LOW_COST` as the best balance. FD_LOW_COST: 30.9 KB internal, 90 KB PSRAM, 6.28 ms per 32 ms frame, 19.6% CPU. Caveat: the page's footnote says these numbers were measured on an ESP32-P4 at 240 MHz.

**Requirements.** AFE input must be channel-interleaved 16 kHz 16-bit with M and R channels ([AFE docs](https://docs.espressif.com/projects/esp-sr/en/latest/esp32s3/audio_front_end/README.html)). Espressif's FAQ says AEC quality depends on hardware: "distortion-free playback, noise-free recording, and a valid echo reference signal" ([ESP-FAQ](https://docs.espressif.com/projects/esp-faq/en/latest/application-solution/audio-development-framework.html)). Reference boards loop the speaker signal back through an ADC channel; a software copy of the playback buffer also works and is what Muse and the CUBE32 SW AEC demo use ([CUBE32 hello_aec_test](https://components.espressif.com/components/cube32esp/cube32_bsp/examples/hello_aec_test)).

**Field evidence.** xiaozhi-esp32 (34K stars) offers device AEC only on specific boards, and uses a "realtime" (voice-interruptible) listening mode only when AEC is on; otherwise it uses auto-stop mode, disables voice processing while speaking, and returns to listening when TTS stops, after the playback queue drains ([application.cc](https://github.com/78/xiaozhi-esp32/blob/417f52d7/main/application.cc), [protocol.h](https://github.com/78/xiaozhi-esp32/blob/417f52d7/main/protocols/protocol.h)). A user with device AEC on reports the first few words of each interruption get lost ([issue 1069](https://github.com/78/xiaozhi-esp32/issues/1069)).

**Is voice barge-in feasible on Slate's S3?** CPU and memory, yes: about 20% of one core and under 100 KB PSRAM for FD_LOW_COST, with Muse showing it fits beside a full UI on an S3 watch. The open risk is acoustic, not compute. Slate has a PDM mic and a small speaker with no hardware loopback, so the reference is a software copy whose delay must be calibrated per board (Muse: 40 to 50 ms), and small-speaker distortion is exactly what the linear filter cannot remove. Muse kept it opt-in after one-board results. Treat voice barge-in as a measured experiment, not a launch feature.

## 13. Home Assistant Voice (cautionary data)

Home Assistant reopens the mic only when the agent sets `continue_conversation`, typically because the reply ends in a question ([HA core PR 139480](https://git.2ari.ca/arian/home-assistant-core/commit/90fc6ffdbfec3038b0d022a4692c4a0f9cc0de8c.patch), [HA 2025.4 notes via issue](https://github.com/jekalmin/extended_openai_conversation/issues/312), [heuristic example](https://github.com/techartdev/OpenClawHomeAssistantIntegration/pull/11)). Two field bugs show the trap: the satellite reopened the mic when the response stream finished, while the speaker was still playing, so it transcribed its own TTS and talked to itself in a loop ([issue 563](https://github.com/esphome/home-assistant-voice-pe/issues/563), [issue 621](https://github.com/esphome/home-assistant-voice-pe/issues/621)). That happened on hardware with an XMOS echo canceller.

---

## Summary table

| System | End-of-turn signal | Default silence or timeout | Follow-up window | Self-hearing approach | What we copy |
|---|---|---|---|---|---|
| Apple Siri | Not published; user Pause Time setting; hold button bypasses | Not published (Default, Longer, Longest) | Back-to-back requests since iOS 17, length not published, glow stays up | Phone AEC; voice interrupt on by default | Hold-to-talk; visible listening state; directedness check on follow-up text |
| Alexa Follow-Up | Acoustic LSTM + ASR hypothesis + pause features, bounded | Bounds not published | Up to 5 s, blue ring lit, ends when it fades or on "stop/thank you/cancel/go to sleep"; not during music | Interrupt by wake word; wake-free interrupt only on Echo Show with camera | 5 s window; fading visual; close phrases; no window during media; wake word as interrupt |
| Google Continued Conversation | LSTM end-of-query detector (research) | Not published | About 8 s speakers, about 10 s Pixel; moving lights or white circle; close phrases | Not documented | 8 s as the upper bound; end on silence or close phrase |
| OpenAI server_vad | Energy VAD | threshold 0.5, prefix 300 ms, silence 500 ms | None (app decides) | Client AEC; interrupt_response | Parameter shape for Slate's endpointer |
| OpenAI semantic_vad | Turn model sets timeout | Max 8 s / 4 s / 2 s by eagerness | None | Client AEC | 2 to 4 s ceiling when not done |
| LiveKit turn detector | Text (Qwen 0.5B) or multimodal model on top of VAD | min 0.5 s / max 3.0 s (0.3 / 2.5 multimodal) | None | Client AEC; 0.5 s min interruption, resume after false interruption | Two-delay endpointing |
| Pipecat Smart Turn v3 | Audio model (8M params) after 0.2 s VAD pause | VAD stop 0.2 s; force at 3.0 s | None | Client AEC | Audio EOU on Modal CPU (17.7 ms) |
| Deepgram Flux | Model-integrated EOT confidence | eot_threshold 0.7; timeout 5000 ms; about 260 ms EOT | None | Client AEC | Eager / Resumed / EndOfTurn event API |
| AssemblyAI | Text check after short silence, forced at long silence | Legacy 0.4 / 400 ms / 1280 ms; now 128 ms / 1280 ms balanced | None | Client AEC | Two-silence model; entity-in-progress stays open |
| Kyutai Unmute | STT pause heads (0.5, 1, 2, 3 s), head 2 > 0.6 | Flush about 125 ms; 7 s user-silence prompt | None | Browser AEC; no VAD interruption for first 3 s | Same model as Slate: wire head 2 now |
| Silero VAD | Neural frame VAD | min silence 100 ms, pad 30 ms (LiveKit 550 ms) | n/a | n/a | Server-side speech/no-speech only |
| ESP-SR AFE | VADNet / WebRTC VAD | vad_min_noise_ms 1000 | n/a | AEC (MR input), FD mode about 20% of a core | Optional AEC experiment |
| Muse Gadget SDK | On-device energy (about -36 dBFS) | 700 ms silence; 2.5 s no-speech cancel; 15 s cap | None | Wake ignored during playback; reply muted at button press; half duplex with 300 ms tail; opt-in ESP-SR AEC | State machine, button rules, playback gating, tail |
| Home Assistant Voice | Server pipeline | n/a | Only when agent asks a question | XMOS AEC, still self-heard when mic reopened early | Open window only after playback drains |

---

## Recommendations for Slate

These are judgments built on the evidence above. Each number cites where it comes from.

### Self-hearing: half duplex now, AEC as a measured experiment

Choice: **the device does not listen to the user while it plays audio.** Concretely:
- While the speaker plays reply audio, the uplink sends nothing (or marked silence), wake detections are discarded and the pre-roll ring is cleared (Muse's rule, [muse_wakeword_glue.h](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse/muse_wakeword_glue.h)).
- "Playback done" means the I2S DMA has drained, not that the server said TTS ended. Then wait a further **300 ms tail** before reopening the mic (Muse `CALL_TAIL_US`, [voice.c](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/main/voice.c); xiaozhi defers listening until playback drains, [application.cc](https://github.com/78/xiaozhi-esp32/blob/417f52d7/main/application.cc)). Reopening on "stream finished" is the exact bug that made Home Assistant's satellite talk to itself ([issue 563](https://github.com/esphome/home-assistant-voice-pe/issues/563), [issue 621](https://github.com/esphome/home-assistant-voice-pe/issues/621)).
- Interruption is by **button**. On press-down, mute the speaker immediately so the press's pre-roll holds no echo (Muse "barge-in echo rule", [muse_input.c](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse/muse_input.c)), tell the server to abort, and start a held-button turn.

Evidence for this choice:
- Even Amazon allows wake-free interruption only on camera-equipped Echo Shows ([Amazon help](https://www.amazon.com/gp/help/customer/display.html?nodeId=T9HzhoGwqM0QwYOe64)).
- Muse, built on similar S3 boards, ships half duplex by default and keeps AEC opt-in after one-board results ([software-aec.md](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/docs/software-aec.md)).
- Espressif ties AEC quality to a clean reference and distortion-free playback ([ESP-FAQ](https://docs.espressif.com/projects/esp-faq/en/latest/application-solution/audio-development-framework.html)). Slate has neither a hardware loopback nor a known-clean small speaker.
- Even with AEC, Unmute needs a 3 s no-interrupt guard ([unmute_handler.py](https://github.com/kyutai-labs/unmute/blob/main/unmute/unmute_handler.py)), and xiaozhi users lose the first words of interruptions ([issue 1069](https://github.com/78/xiaozhi-esp32/issues/1069)).

AEC experiment, later, gated by Muse's checklist: ESP-SR `AEC_MODE_FD_LOW_COST` on a software reference with a bench-measured delay. About 20% of one core and under 100 KB PSRAM ([ESP-SR AEC](https://docs.espressif.com/projects/esp-sr/en/latest/esp32s3/acoustic_echo_cancellation/README.html), P4-measured). Unlock in this order: (1) "Hey Slate" during playback, (2) plain voice barge-in, which needs at least 0.5 s of speech (LiveKit default) and a false-interruption resume.

### Follow-up window

- **Length: 5 s by default, 8 s when the reply ends in a question.** Alexa uses up to 5 s ([The Verge](https://www.theverge.com/2018/3/9/17101330/amazon-alexa-follow-up-mode-back-to-back-requests)) and Google speakers about 8 s ([Google help](https://support.google.com/assistant/answer/9249169?hl=en)). Home Assistant only reopens when the agent asks something ([HA PR](https://git.2ari.ca/arian/home-assistant-core/commit/90fc6ffdbfec3038b0d022a4692c4a0f9cc0de8c.patch)). The agent sets an `expects_reply` flag; fall back to a trailing "?" check.
- **Starts** 300 ms after the speaker drains (above). The clock counts until speech starts. Once speech starts, normal endpointing takes over.
- **Cue: visual only.** A listening ring on the 240x320 screen with an arc that visibly shrinks over the window, then fades out. Alexa's ring stays lit and fades ([The Verge](https://www.theverge.com/2018/3/9/17101330/amazon-alexa-follow-up-mode-back-to-back-requests)); Google uses moving lights or a white circle ([Google help](https://support.google.com/assistant/answer/9249169?hl=en)). Skip an earcon here: a tone right after TTS adds latency and is one more sound the half-duplex gate must cover.
- **Closes on:**
  - no speech start before the window ends;
  - any button press (tap closes, hold starts a turn);
  - close phrases "stop", "thanks", "thank you", "that's all", "I'm done", "go to sleep" checked on the server transcript ([Engadget](https://www.engadget.com/2018-03-10-amazon-alexa-follow-up-mode.html), [Google help](https://support.google.com/assistant/answer/9249169?hl=en));
  - media playback;
  - a follow-up that fails a server directedness check: an empty or very short transcript, or an LLM yes/no on "is this aimed at the assistant, given the last exchange" (Apple's approach, [arXiv 2411.00023](https://arxiv.org/abs/2411.00023)). A rejected follow-up drops silently and closes the window.
- **Chaining:** after a follow-up reply, open the next window under the same rules. No cap on chain length is needed because each window needs fresh speech.

### End-of-turn timeouts (server side, after speech has started)

Signal priority: Kyutai pause heads (already in Slate's STT model, [Kyutai STT](https://kyutai.org/stt/)); otherwise a transcript rule; energy or VAD silence as the clock.

- **Base silence timeout: 800 ms.** Used when there is no semantic opinion. Sits between Muse's 700 ms ([Kconfig](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse_wakeword/Kconfig)) and Slate's current 900 ms; above OpenAI's 500 ms default, which its own docs say can jump in on pauses ([openai-python](https://github.com/openai/openai-python/blob/main/src/openai/types/realtime/realtime_audio_input_turn_detection_param.py)).
- **Fast timeout when the turn looks complete: 350 ms.** Use when Kyutai head 2 is above 0.6 (Unmute's threshold), or the transcript ends in terminal punctuation with no trailing connector. Matches LiveKit's multimodal min delay of 0.3 s ([LiveKit reference](https://docs.livekit.io/reference/agents/turn-handling-options/)) and Flux's about 260 ms ([Flux quickstart](https://developers.deepgram.com/docs/flux/quickstart)). Then run Unmute's flush: feed the STT's 500 ms delay as zeros, about 125 ms at 4x real time ([Kyutai STT](https://kyutai.org/stt/)).
- **Slow timeout when it looks mid-sentence: 2.5 s.** Use when the transcript ends in "and", "but", "the", "to", "um", "uh", a comma, or digits (AssemblyAI's entity rule, [AssemblyAI](https://www.assemblyai.com/docs/streaming/turn-detection); Kyutai's digit failure, [issue 152](https://github.com/kyutai-labs/delayed-streams-modeling/issues/152)), or when the head says not done. Matches LiveKit's multimodal max of 2.5 s and sits between OpenAI semantic_vad high (2 s) and medium (4 s).
- **Silence backstop: 3.0 s** regardless of signal (Smart Turn `stop_secs` 3.0, [Pipecat](https://github.com/pipecat-ai/pipecat/blob/main/src/pipecat/audio/turn/smart_turn/base_smart_turn.py); LiveKit `max_delay` 3.0).
- **No speech after wake: 2.5 s, then cancel and upload nothing.** Muse's "main false-trigger defence" ([Kconfig](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse_wakeword/Kconfig)). Slate's current 6 s is generous. Follow-up windows use their own 5 s or 8 s instead.
- **Max turn length: 20 s hands-free** (keep Slate's current cap; Muse uses 15 s, [Kconfig](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse_wakeword/Kconfig)). Show the ring turning amber at 15 s.
- **Optional, later:** start the LLM on the fast-timeout candidate and cancel if speech resumes (Flux's EagerEndOfTurn and TurnResumed pattern, which saves 100 to 200 ms at 50 to 70% more LLM calls, [Deepgram](https://developers.deepgram.com/docs/flux/voice-agent-eager-eot)). If the Kyutai heads are missing from Slate's checkpoint, Smart Turn v3 on Modal CPU (17.7 ms, [Daily](https://www.daily.co/blog/announcing-smart-turn-v3-with-cpu-inference-in-just-12ms/)) is the drop-in audio alternative.

### Buttons

- **Hold to talk.** A press becomes a talk turn after 250 ms held. Release ends the turn with a 250 ms tail. No silence endpointing while held. 60 s safety cap (a judgment call: Muse caps held turns at 15 s, Siri hold has no stated cap). Sources: Muse timings ([voice.c](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/main/voice.c)), Siri hold behavior ([MacRumors](https://www.macrumors.com/how-to/make-siri-listen-for-longer/)).
- **Press during a reply:** mute at touch-down, abort server-side, and the hold becomes the next turn.
- **Press while waiting for speech after a wake** (Muse ARMED) cancels. **Press while a hands-free turn is capturing** converts it to held, and release ends it ([muse_wakeword_core.c](https://github.com/facebookincubator/muse-gadget-sdk/blob/main/esp32/components/muse_wakeword/muse_wakeword_core.c)).
- **Tap during a follow-up window** closes it.

### Things to verify before building

1. Whether Slate's `kyutai/stt-1b-en_fr` checkpoint carries the extra heads. Kyutai's script uses the `-candle` checkpoint for VAD ([stt_from_file_pytorch.py](https://github.com/kyutai-labs/delayed-streams-modeling/blob/main/scripts/stt_from_file_pytorch.py)).
2. The speaker-to-mic delay and the echo level at max volume on the real board. This sets the 300 ms tail and decides whether the AEC experiment is worth running.
