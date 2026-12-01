# Slate

A portable voice assistant for everyday tasks. The ESP32 only records the microphones, drives the display and speaker, and talks to the cloud over Wi-Fi. Speech, the agent, its tools, and the browser all run on Modal. React handles setup and approvals.

## Code

| Path | Work |
| --- | --- |
| `firmware/` | ESP32 firmware |
| `server/slate/voice/` | Audio streaming, speech recognition and generation |
| `server/slate/agent/` | Model calls and task execution |
| `server/slate/browser/` | Browser sessions, tools and result checks |
| `server/slate/access/` | Accounts, pairing, permissions and credentials |
| `web/` | Setup, approvals and user control |
| `hardware/` | KiCad project and board sources |

One Python backend, deployed by [server/slate/cloud.py](server/slate/cloud.py). Keep model calls with the agent and permission checks in access. The web app never gets provider secrets.

## Setup

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), [Node 24](https://nodejs.org/), and Opus (`brew install opus` on macOS, `libopus0` on Debian or Ubuntu), then:

```sh
make setup
make agent-setup   # download and verify the pinned Hermes source
make agent-login   # authorize Hermes with your Codex subscription
make cloud-setup   # create the slate-cloud Modal secret and upload the Hermes login
make cloud-deploy  # build and deploy the Slate service
```

`make cloud-deploy` runs one Modal container with the Slate service, the Hermes gateway, the device MCP server, and the browser supervisor, and writes the service URL to `.local/cloud.json` with a generated device token. Do not commit `.local`. `make cloud-logs` follows the container's logs. Hermes keeps its home on the container's disk; its login, memories, sessions, skills, scheduled jobs, and databases are copied to the `slate-hermes` volume every five minutes and on shutdown, and restored on start. `make cloud-setup` uploads the local Hermes login only when the volume has none, so later runs keep the cloud's refreshed tokens.

Web searches go through Hermes with [Parallel](https://parallel.ai) one-shot search when Doppler has `PARALLEL_API_KEY`: `make cloud-setup` copies it into the Modal secret, Hermes gets `web.search_backend: parallel`, and each search is capped at 6 s and each page read at 20 s, both with no retries and no fallback to Hermes's free search ring, so a search is a visible tool step and the agent's short spoken preamble plays while it runs. With the key in its environment Hermes also reads pages through Parallel. Without the key nothing changes: the model keeps OpenAI's built-in search. To switch Parallel off on an app that has it, run `make cloud-setup SEARCH=native` (only `native` and `parallel` are accepted, and `make cloud-deploy` does not change the choice), which rewrites the secret without the key and restarts the container. The choice is kept in the app's `.local` settings, so later setups keep it until `make cloud-setup SEARCH=parallel`. The agent says its short preamble only before tools that look something up, remember something or change the orb or screen, never before one that sends, buys, posts, pays or runs a command.

The Mac runs only the simulator: `make sim` boots the firmware in QEMU, gives it a network through QEMU's Ethernet model, and provisions it with the URL and token from `.local/cloud.json`.

The service serves the web app at its own URL. `make setup-link` prints a single-use link, good for an hour, that signs a browser in as the owner with an HttpOnly, SameSite=Strict cookie; open it on the computer or Android phone you set Slate up from. For development, `make web` runs Vite on [localhost:5173](http://127.0.0.1:5173) and proxies `/api` to a local service on port 8000.

## Setting up a Slate

Everything happens in the web app, with no terminal:

1. **Connect.** Turn Slate on. It shows its name and a pairing code. Choose Pair Bluetooth and type the code into the box the computer or phone shows, or choose Use a USB cable. Safari, Firefox and every iPhone and iPad browser have neither Web Bluetooth nor Web Serial, so the page says to open it in Chrome or Edge on a computer or an Android phone.
2. **Link.** Right after pairing, the page sends `link <service origin>`. Slate draws a fresh 32-byte token, stores it with the socket URL, and answers with only the token's SHA-256. The page registers that hash under the owner's account, so the token never leaves Slate except as the bearer on its own TLS socket, and the server stores only hashes, in a file on the volume.
3. **Wi-Fi.** Slate scans and lists networks with their signal and security, strongest first. Personal networks take a password. Work or school networks take a username and password; the page looks up the school in the eduroam directory by the part after @, or by name, and sends its CA certificate, server name and outer identity so Slate checks the network before sending the password. A phone hotspot gets iPhone and Android steps; Slate only uses 2.4 GHz. Wrong passwords, names Slate can't see, rejected sign-ins and weak signals come back as plain reasons within seconds, and Slate keeps its previous network until a new one works.
4. **Online.** After the join and an internet check, Slate ends Bluetooth setup and connects. The page watches the service, not Bluetooth, to see it come online. A captive portal or a network with no internet is named as such, with Slate's Wi-Fi address for networks that register devices.
5. **Say hello.** The page shows what Slate heard and said on its first voice turn.

Later, a Slate's page changes or adds Wi-Fi (an online Slate reopens setup when asked; an offline one reopens it when BOOT is held five seconds), renames it, or removes it, which revokes its token at once and, when it is online, tells it to forget the token and wait for setup. Linking the same Slate again keeps its record and kills the old token. Try it with a demo Slate from the Connect step: the page simulates the device, including failures, and links a real token to the service.

`python -m slate.setup_bridge` boots the simulator image and serves its Bluetooth on `ws://127.0.0.1:8766`; open the web app with `?bridge=ws://127.0.0.1:8766` to set up the QEMU firmware from the browser.

`make check` runs lint, formatting, tests and the web build.

## Agent

Slate owns the voice connection, cancellation, and approval UI. Hermes owns the tool loop, session search, and persistent memory. Hermes has web search and extraction, image analysis, a terminal, files and Python code execution (all in a Modal sandbox), skills, task planning, delegated agents, scheduled jobs, account connections, memory, past-chat search, the browser, and the device SDK. Its clarifying-question tool has no channel through the API server, so Slate asks follow-up questions in its spoken reply. The `slate-guard` plugin in [hermes/slate-guard](hermes/slate-guard) sends any tool that would send a message or spend money to Slate's approval prompt; browser clicks are judged by the label of the element they hit, and Enter on a checkout page or a typed card number also needs approval. `uv run python scripts/check_agent.py --tools` checks web search, the Modal terminal, and a denied purchase on a test shop. Its source and dependencies are pinned in [experiments/agent.toml](experiments/agent.toml); the cloud image builds from the same verified source archive as the local `.local/hermes` cache.

The cloud container starts our own headless Chromium in a Modal sandbox, with authenticated CDP. Each sandbox lasts four hours; the supervisor checks it every minute, replaces it when it stops, and writes the new address to Hermes's `browser.cdp_url`, which Hermes rereads without a restart. `make agent` and `make browser` still run the same setup on the Mac for local evaluations.

With the cloud service deployed:

```sh
make agent-check   # exact model/provider route and conversation recall
make agent-check ARGS="--browser --memory --voice"  # browser form, cross-session memory, simulated spoken turn
make agent-check ARGS=--status                      # latest receipts
```

The browser check reads a random code from a synthetic page, fills its form, and checks the resulting DOM independently. The memory check creates and removes a synthetic preference. The voice check feeds a shared WAV through QEMU's mic into the firmware, which streams it to the cloud over its own TLS WebSocket; the check reads the transcript, the reply, and the amount of speech the firmware received from its serial log. Reply WAVs and detailed traces stay in `.local/agent-runs`.

`doppler run -- uv run python scripts/check_managed.py --browser` checks the managed OpenAI Agents API directly with its key from `doppler run`. Managed browser tests use OpenAI's hosted desktop; Hermes uses our Modal browser. These are capability checks, not a controlled harness ranking.

`make profile` profiles three voice turns against the cloud with the shared spoken fixture, using a Python client that speaks the firmware's socket protocol. Run `make voice-deploy` after changing speech code. Receipts include connection and turn setup, STT queues and decoding, agent first visible text, CSM first acoustic frame and decoded PCM, and the first non-silent reply audio the client receives. `ARGS="--repeats 5"` changes the sample count. Profiling is opt-in; normal speech uses the PCM streamer without CUDA timing.

`make profile WHAT=turns APP=<experiment app>` times every supported turn type through the device protocol (quick answer, weather for a named city and for the Slate's home with no place named, a news question answered by web search, memory store and recall after reconnecting, orb action, a terminal action it declines at the approval, background task, reminder), five runs each by default (`ARGS="--runs 3 --kinds store,recall"`). It prints transcript, first reply text and first reply audio after the end of the recording, how many turns took over 10 s, and a correctness check per turn, and appends each turn to `.local/turns.jsonl`. It refuses the live app.

The device's clock and the server's clock are never subtracted from each other. End-to-audible runs from the client's end message to the first non-silent reply PCM it receives, so it includes the network both ways; server spans start when the server receives end. Generation and playback overlap, so the report does not subtract whole generation spans to estimate latency without inference. Provider queueing, prefill, and reasoning remain combined within agent TTFT. CSM's first acoustic frame is not playable audio. Compare initial and loaded-model calls separately; profiling can perturb execution.

Short live voice turns pass, but some device-confirmation replies still reach CSM's generation limit without an end token. The voice turn reports an error even when its device commands were acknowledged. These checks do not establish speech-model reliability; failures and successful trials are recorded separately in the experiment log.

Hermes receives one `execute_device_code` MCP entry point by default. Hermes's tool search is turned off so the model sees every enabled tool's schema directly instead of looking it up first. Its Python REPL exposes `device.set_orb(color, radius)`, `device.show_text(text)`, and `device.get_status()`. Pydantic validates requests and firmware receipts; each active voice turn has a separate capability scope. Successful commands include matching request IDs and firmware revisions. Failed programs report already-applied actions, and their REPL state is discarded. Text is limited to 64 printable ASCII characters; radius is 10–45 pixels.

Monty runs as a bounded subprocess of the device MCP server inside the cloud container, next to the device route, so a device call never leaves the container until it reaches the device's socket. It exposes only the listed methods and has no host files, network, or shell access. It does not replace the Chromium/Linux sandbox.

`SLATE_DEVICE_MODE=modal make cloud-deploy` runs the same Python SDK in CPython 3.12 inside a Modal Sandbox with internet access. The sandbox calls the public device route itself, with the turn's scope as a bearer token; the scope stops working when the turn ends. Each scope gets a fresh interpreter in a warm sandbox; a spare is kept ready for the next voice turn. A timeout or cancellation terminates the whole sandbox. `SLATE_DEVICE_MODE=tools` selects the three separate MCP tools for comparison.

```sh
make sim-check SIM_CHECKS=device  # real firmware commands and OLED SPI pixels
make device-code-check            # Monty against QEMU through the HTTP device route
make profile WHAT=device_code     # time tools and Monty; ARGS="--layer agent" for local Hermes turns
```

The profile runs one composed task (set the orb, show text, read status) against QEMU firmware. `ARGS="--layer exec"` times each runtime in-process and through the MCP stdio boundary. `ARGS="--layer modal"` runs Monty inside a Modal container against an in-container fake device. `ARGS="--layer agent"` restarts the local Hermes once per mode in ABC/CBA order and times full turns with fresh sessions. Results append to the experiment log.

The code-runtime check replaces the device socket with a fixture and verifies actual firmware state, pixels, partial failures, and expired scopes. Pressing Talk while a reply is in progress interrupts it: the client drops queued speech immediately, and the server revokes device access and cancels transcription, agent, and speech work before starting another turn. This is button-triggered interruption; automatic speech detection is not implemented. Managed final-answer deltas feed sentence synthesis; Hermes waits for its final answer because its run stream does not preserve the phase labels needed to safely speak deltas. Both paths stream CSM's decoded PCM. CSM uses its pinned upstream sampling defaults; reaching the generation limit without an end token remains an error.

Replies start with one or two sentences to speak; anything after a line containing only `---` is shown but not spoken. Work that will take more than about a minute runs as a background Hermes subagent, and the spoken turn ends once it starts. Slate watches the Hermes session for the result, runs a follow-up turn when no one is talking, and speaks it; the browser shows it as an announcement. Turns have no fixed time limit: Talk interrupts them, and Hermes stops subagents that stop making progress. `check_agent.py --tools` also checks the spoken summary and a background task.

`SLATE_HARNESS=hermes|openai` selects the backend. `SLATE_MODEL` selects the requested model; `SLATE_PROVIDER` selects Hermes's provider. Authorize that provider in the Hermes profile before changing it, and set the same model/provider on Hermes and the Slate server. Each completed run checks the observed route and rejects an unexpected fallback. API-compatible providers can be tested through upstream Hermes; model/tool compatibility still needs its own evaluation.

This is a single-user experiment. A new conversation does not isolate Hermes's persistent memory from other conversations in the same profile. Account isolation and enrollment need separate profiles before this serves multiple people.

## Evaluations

[experiments/progress.jsonl](experiments/progress.jsonl) is the append-only experiment log. It includes failures, source revisions, protocol identifiers, and denominators. Raw traces are private and ignored. Smoke checks and benchmark scores have separate scopes.

We use two external suites:

- [Sierra's τ benchmark](https://github.com/sierra-research/tau2-bench): policy-following, multi-turn task execution, and verified tool/state outcomes. The pinned repository now calls its protocol τ³; start with its airline text tasks. Retail references need auditing because upstream issue 499 reports incorrect expected results.
- [LongMemEval](https://github.com/xiaowu0162/LongMemEval): recall across timestamped conversations, updates, reasoning, and abstention. Use the cleaned V1 S dataset's complete histories with an isolated Hermes profile per question. The session-search arm uses Hermes's native search; full-context and no-memory arms show the retrieval gap. This pilot does not test learning memories through natural conversations.

```sh
make eval ARGS=setup
make eval                          # LongMemEval, three questions
make eval ARGS="tau --task-id 18"
make eval ARGS=tau-audit
```

Memory runs freeze the sample, dataset, model, source, and judge. They use the pinned upstream answer rubric with a GPT-6.1 Sol Responses judge; this is a custom judge protocol, not an official leaderboard result. `make eval ARGS="tau --task-id 18"` runs the same seeded airline task through Hermes's MCP tools and the managed Agents API's function handlers, with the official environment and outcome evaluator. `TASK=18` selects the task; the default is one seeded sample, one trial per harness. `make eval ARGS=tau-audit` separately audits all airline gold references. Small pilots establish the pipeline and expose failures; they do not establish performance on the full suites or pass^4 reliability.

## Device connection

A device opens one WebSocket to `wss://<service>/api/device/socket` with `Authorization: Bearer <device token>`. Browsers, which cannot set that header, offer the subprotocols `slate` and the token instead. Control messages are JSON text frames; audio is binary 16-bit little-endian mono PCM.

| Direction | Message |
| --- | --- |
| Device → Slate | `{"type":"hello","rate":16000,"speaker_rate":16000}` first; the server resamples the mic to 24 kHz and reply speech to `speaker_rate` |
| Device → Slate | `{"type":"start"}`, binary mic frames, then `{"type":"end"}`; `{"type":"cancel"}` discards the turn |
| Device → Slate | `{"type":"live"}` starts a live call and `{"type":"hangup"}` ends it; mic frames stream the whole call |
| Device → Slate | `{"type":"receipt", ...}` for each command, with the firmware's state or an `error` |
| Slate → device | `turn`, `transcript` and `reply` (`text`, `final`), `tool`, `approval`, `error`, `cancelled`, each with `turn_id` |
| Slate → device | `{"type":"command","request_id","operation","arguments"}` for `set_orb`, `show_text`, `get_status` |
| Slate → device | binary reply speech at `speaker_rate`, sent about 0.2 s ahead of playback |
| Slate → device | `live` with `state` `started` or `ended` (`seconds`, maybe `error`), and `heard` and `said` word deltas, each with `call_id` |

A live call runs GPT-Live in the service. GPT-Live listens the whole time, decides when the user has finished and when to stop talking, and hands questions and tasks to Hermes. Each handoff gets the words said since the previous one, plus the device scope and approvals of a turn of its own; GPT-Live speaks the part of Hermes's answer before `---`. If GPT-Live's connection drops, the call starts a new session seeded with the conversation so far. Background results arriving during a call are given to GPT-Live to say. Its voice prompt is [live.md](server/slate/voice/live.md), and it needs `OPENAI_API_KEY`, which `make cloud-setup` copies from Doppler into the Modal secret.

`GET /api/voice/engines`, with the device token, returns the speech engines the service runs, such as `{"stt": "moshi", "tts": "gemini"}`. `GET /api/voice/reports`, with the device token, returns timing, usage, and words for the connected device's recent turns and live calls, including a call in progress. `SLATE_PROFILE=1` on the service adds speech-model timings to turn reports.

One device is connected at a time; a new connection replaces the old one. Recordings are limited to two minutes. To send a recording as a device, without QEMU:

```sh
uv run python -m slate.voice simulate .local/voice-check.wav
```

It reads a mono 24 kHz, 16-bit WAV, streams it at 16 kHz in real time, prints the transcript and answer, and saves the returned speech to `.local/reply.wav`.

## Test console

`make demo` opens the board console at http://127.0.0.1:9224. Plug the board in over USB and it connects by itself. Besides Hold to speak and Live call, it shows:

- a health row: USB serial, Wi-Fi with signal strength, the cloud connection, whether `slate-stt` has a warm container on Modal, checked every 20 seconds, and the reply voice the deployed service reports at `GET /api/voice/engines`: Gemini needs no warming, and CSM shows `slate-tts` warm or cold
- the last turn's timing from the end of speech to the transcript, the first reply text, and the first reply audio received by the board, about 160 ms before it is heard, measured from the board's serial lines, with the service's own timing from `GET /api/voice/reports` under each
- Clear display, Speaker test (a half-second 440 Hz tone), and Wi-Fi, which sends the same provisioning commands as `make provision` so the board can move between networks and phone hotspots
- Test plan, the breadboard checklist with what to look for at each step, starting with `make flash` since the server and firmware change together

## Speech

Reply speech comes from [Gemini 3.8 Flash-Lite TTS](https://ai.google.dev/gemini-api/docs/speech-generation), streamed as 24 kHz PCM with about 0.35 seconds to first audio and no cold start. It needs `GEMINI_API_KEY`, which `make cloud-setup` copies from Doppler into the Modal secret. If a sentence sends no audio within 4 seconds, it is requested once more before the turn fails. `SLATE_TTS=csm` switches back to [Sesame CSM 1B](https://huggingface.co/docs/transformers/model_doc/csm).

[Kyutai STT](https://modal.com/docs/examples/streaming_kyutai_stt) and CSM run in separate Modal apps, `slate-stt` and `slate-tts`. Both cache their weights and shut down after 60 seconds idle, so the first turn after a pause waits for a GPU to start: about 6 seconds for STT and 23–31 seconds for CSM.

For a demo, `make voice-deploy DEMO=1` keeps both apps warm for 10 minutes after the last turn. Run `make voice-deploy` afterward to go back to 60 seconds.

Use the `sudarshan-1` Modal profile. CSM needs a Modal secret named `slate-huggingface` containing `HF_TOKEN`, with access to `sesame/csm-1b`.

```sh
make voice-deploy
make voice-check
```

The check generates speech, saves `.local/voice-check.wav`, and transcribes it. To use each model:

```sh
export MODAL_PROFILE=sudarshan-1
uv run python -m slate.voice tts "Slate is ready."
uv run python -m slate.voice stt .local/speech.wav
```

STT accepts mono 24 kHz, 16-bit PCM WAV files up to 120 seconds. TTS returns the same format and errors if it cannot finish within `--max-seconds` (default 15, max 30). CSM has no reference voice yet. Modal credentials stay on the backend.

## Firmware

The target is the original ESP32, on an ESP32-WROOM-32 dev board. The `esp32dev` image uses its Bluetooth radio. The `sim` image runs the same application with the NimBLE host connected over UART1 to the simulator:

```sh
make firmware   # build for the ESP32-S3 board; FIRMWARE_ENV=esp32dev for the WROOM-32 prototype
make firmware FIRMWARE_ENV=sim # build for QEMU
make flash      # write it to the board
make monitor    # serial console at 921600 baud
make pair SSID=<name> PASSWORD=<password> # set up a nearby board over Bluetooth; takes IDENTITY= like make provision
make sim-setup  # build the patched QEMU, once
make sim        # run the simulator image in QEMU with a browser preview
make sim-check  # run the simulator checks
make bench      # flash the board and run the hardware checks
```

An unconfigured device advertises as `Slate-XXXX`, where `XXXX` is the last two bytes of its Bluetooth address. Pair using the six-digit code on the OLED. Setup uses LE Secure Connections with an authenticated, encrypted link and does not retain a bond. Serial prints the code as `slate.ble: passkey NNNNNN`. `make pair` finds the board from the Mac, sends the Wi-Fi settings and the cloud address from `.local/cloud.json`, and waits for `done`; macOS asks for the code.

QEMU has no Bluetooth radio, so the simulator never appears to the Mac as a Bluetooth device. Instead, the simulator carries UART1 to `server/slate/bluetooth.py`, which acts as the controller and as a phone. `make sim-check` uses it to check advertising, the rejected unpaired write, a wrong code, pairing, saving both settings, shutdown, and the first message to a local cloud.

The setup service is `5a7e0001-6a1b-4c3e-9f5d-8b2c1e0d4a10`. Setup is one stream of text lines. Write bytes to characteristic `5a7e0002-6a1b-4c3e-9f5d-8b2c1e0d4a10` in as many writes as you like; the board runs each line when its `\n` arrives, and drops a line over 767 bytes whole with `error length`. Subscribe to `5a7e0003-6a1b-4c3e-9f5d-8b2c1e0d4a10` for reply lines, each ending in `\n` and sent in notifications of the negotiated ATT MTU minus 3 bytes, which wait for NimBLE's buffers rather than drop; a read returns the last whole reply. Both characteristics require pairing. The preferred ATT MTU is 256. Over serial the same lines go as `!<line>`, and every reply is printed as `slate.setup: <line>` whether or not Bluetooth is open, so a browser on Web Serial reads the same replies.

The web app speaks setup protocol v2: `hello`, `scan` (up to 12 networks, strongest first, with security and channel; the board first asks the phone for a 5 s link timeout so the scan cannot drop the link), `link <https origin>` (the board mints its own device token, keeps it, and answers with the token's SHA-256 and its hardware id), `join` (network name, password and the enterprise fields in base64url, answered with `joined <ip>` and `online`, `error portal`, or `error join <reason>`: wrong_password, not_found, rejected, weak_signal, no_address or timeout, the first three within a few seconds), `networks`, `forget`, `finish` and `erase`. [setup_protocol.py](server/slate/setup_protocol.py) is the reference for every line, and [setup_protocol.json](tests/vectors/setup_protocol.json) holds the vectors that the firmware's [setup_line.cpp](firmware/main/setup_line.cpp), compiled on the Mac by `make check`, and the web app both pass. The older lines still work: `net wifi <ssid> <password> [<identity> [<anonymous identity> [<server domain>]]]`, `net ca clear`, `net ca add <PEM line>`, `net eth`, and `cloud <url> <token>`, with `ready`, `ca cleared`, `ca staged <bytes>`, `saved net`, `saved cloud`, `net up <ip>`, `net down`, `error <reason>` and `done`. Setup finishes once a join is online and the board holds a token, or on `finish`; a captive portal leaves it open so the web app can offer another network. An open setup on a board that already has a network and a token closes after 5 minutes without a phone. Holding BOOT for 5 s with no approval waiting, or a `{"type":"setup"}` frame from the service, reopens it. A `{"type":"revoked"}` frame followed by close 4401, or close 4401 alone on a verified TLS socket, erases only the token and reopens setup; a refused handshake or any transport error never erases anything. The board keeps up to four Wi-Fi networks and rejoins the strongest saved one in range.

Send `!setup` over serial to reopen setup. The board reboots into setup if its controller memory has already been released; ESP-IDF cannot restore that memory during the same boot. The simulator reopens setup directly. Once network and cloud settings are saved, setup sends `done`, stops NimBLE, and returns the board's controller memory to the heap. Cloud operation then continues without a reboot. A configured board also releases controller memory at boot.

`make flash` and `make monitor` pick the board automatically when exactly one USB serial port is present. With both of the S3 DevKit's ports plugged in, they pick the port the image's console uses: the native port marked USB, `/dev/cu.usbmodem*`, for `slate-s3`, `slate-s3-bringup` and `slate-s3-voice-test-tft`, and the port marked UART otherwise. Flashing works on either port. Otherwise pass `PORT=/dev/cu.<port>`. Over serial, send `0` through `5` for idle, listen, mute, transcribe, respond, or error; `l`, `r`, or `m` (while idle) to pick the left mic, right mic, or their mix; `a` or `x` to turn audio streaming on or off; `t` to play a half-second 440 Hz speaker test without blocking the mic or display; and `c` to start or end a live call. In listen, the firmware prints the mic's sample count, RMS, and peak every half second. With streaming on, it also sends the filtered mic audio as binary frames: a zero byte, a two-byte little-endian length, then 16-bit samples. Text never contains a zero byte, so the host can tell them apart. The ROM's boot messages use 115200 baud and look garbled at 921600.

The firmware reaches the cloud on its own. Provisioning is stored in flash and sent over serial: `!net wifi <ssid> <password>` on the board or `!net eth` in QEMU, then `!cloud <wss URL> <device token>`. `make provision SSID=<name> PASSWORD=<password>` sends both to a connected board using `.local/cloud.json`; names and passwords may hold spaces and either quote mark, but not both.

Enterprise Wi-Fi such as eduroam signs in with PEAP and MSCHAPv2. Add `IDENTITY=<username@realm>` and leave out `PASSWORD` to type it at a prompt that keeps it out of the shell history: `make provision SSID=eduroam IDENTITY=<username>@purdue.edu ANONYMOUS_IDENTITY=anonymous@purdue.edu`. The serial line becomes `!net wifi <ssid> <password> <identity> [<anonymous identity> [<server domain>]]`; the outer EAP identity is the anonymous identity when given and the identity otherwise. To check the RADIUS server's certificate, pass `CA_CERT=<root.pem>` and optionally `SERVER_DOMAIN=<radius host>`: the script first sends `!net ca clear` and one `!net ca add <line>` per PEM line, up to 3000 bytes, and the next enterprise join uses and saves it. Without a CA certificate the board joins without checking the server and logs a warning on every join, since a look-alike network could take the sign-in. The identity, password, anonymous identity, server domain and CA certificate live only in the board's flash settings beside the network name, are saved only once the board joins, and roll back to the previous network when the join fails within 30 s. Each saved network is one flash record, and each CA certificate is stored once however many saved networks use it. When the network rejects the sign-in, a join in progress rolls back at once, and a saved network waits 60 s before trying again, doubling up to 15 minutes, so a changed password cannot lock the account. The board only joins the network name with enterprise security, never an open network of the same name. The password is never logged. The demo's Wi-Fi form has the same username and anonymous identity fields. Above the network driver the code is the same on both: TLS pinned to the ISRG roots, the WebSocket client, and the protocol above, in its own FreeRTOS task. Entering listen sends `start` and streams the selected mic; leaving it for transcribe sends `end`. The firmware logs `slate.transcript:`, `slate.reply:`, and `slate.reply.audio:`, and plays the reply speech on the speaker.

The mic schematic has two MP34DT01-M parts that share PDM clock and data: MK1 has L/R grounded (left slot) and MK2 has L/R tied high (right slot). The breadboard has one mic for now, on the left slot. I2S0 turns both slots into interleaved 16 kHz PCM. The firmware picks left, right, or an even mix, removes DC, and queues up to one second of audio. Mute and cancel clear the queue and the filter; transcribe keeps the queue so it can drain. The orb grows and brightens with the mic level while listening.

### Board description

[hardware/board.toml](hardware/board.toml) says which part is wired to which pin. [hardware/parts.toml](hardware/parts.toml) lists the parts we can use, with inventory counts from the class sheet, pin limits, supply range, and datasheet timing. `make board` checks the wiring and writes [firmware/main/board.h](firmware/main/board.h); `make firmware`, `make flash`, and `make check` run the same check. It rejects pins the chip lacks, input-only pins driving a part, flash/PSRAM/USB pins, shared pins, supply mismatches, and a PDM clock outside the mic's range. It warns about boot pins, SPI clocks above the datasheet limit, and wires long enough to ring (`wire_cm` on a device). To try another board, change `mcu`; `esp32-wrover-e`, for example, fails because its PSRAM uses GPIO16/17.

Current wiring: OLED clock GPIO18, MOSI GPIO23, CS GPIO5, D/C GPIO16, reset GPIO17 at 16 MHz; PDM clock GPIO26 and data GPIO36; speaker BCLK GPIO14, LRCLK GPIO25, and DIN GPIO27. The amplifier’s BCLK wire must use GPIO14 so it does not share the mic clock. GPIO39 is input-only on the ESP32 and cannot drive the PDM clock. The SSD1351 datasheet lists 4.5 MHz as its SPI limit; the panel works at 16 MHz on the bench, so the checker only warns.

### 2.0 inch TFT

The Adafruit 4311 2.0 inch 320x240 IPS TFT, an ST7789, runs from its own image: `make flash FIRMWARE_ENV=slate-s3-voice-test-tft`, and `make monitor FIRMWARE_ENV=slate-s3-voice-test-tft` so crash traces decode against the right build. Its serial console is the S3's native USB port, the one marked USB, so that one cable flashes it, shows its log and takes serial commands, `make demo` included. The default image keeps its console on the UART port. On native USB the firmware never waits for the host: with no host reading, the oldest unread log lines are dropped rather than stalling the display or audio. `[device.tft]` in [hardware/board.toml](hardware/board.toml) puts it on the OLED's pins, SCK 12, MOSI 11, CS 10, D/C 14 and reset 21, with the backlight unwired, which leaves it fully on. That is the one place to change its pins. `replaces = "oled"` lets the checker accept the shared pins. A wired backlight goes in as `backlight = <GPIO>`, and the firmware drives it high.

The firmware sets the panel up at 8 MHz, then draws at `spi_hz`, 26.67 MHz by default, which is the 80 MHz SPI clock divided by 3. It runs in landscape. The orb is drawn at 1.3 times the OLED's scale and sits on the screen's exact center while there is no text. When `show_text` puts text up, the orb moves up into the top 184 rows and the text gets up to three centered lines of 26 characters below it, wrapped at spaces, with at least 4 pixels clear below the last line; when the text clears, the orb moves back to the center. Each frame sends only the orb's bounding box, and the text strip when the text changes; the frame where the orb moves sends one box covering its old and new places and the text strip, from a frame buffer in PSRAM, so the orb holds 33 fps where full frames would manage about 18. Each frame is still reported on the `slate.oled:` line that `make bench` reads. The build refuses a `frame_hz` the clock cannot carry for the largest orb, so 16 MHz needs `frame_hz = 23`. If the frame buffer, SPI or the display task fails, the log says `slate.display: ERROR`, and voice and serial keep working. The panel is write-only, so a dead or miswired panel shows up only on the screen.

Over serial in that image, `b` shows labeled color bars and corner labels until pressed again. Wrong colors, a mirrored or rotated picture, an offset, and noise from too fast a clock each look different. `k` sets the panel up again and draws at the next clock, 16, 8 and 40 MHz, then back to 26.67 MHz, without a rebuild. A blank screen that comes alive at a slower clock means the jumpers are too fast; blank at every clock points at the wiring or the panel.

To go back with `make flash`, select the OLED by hand first, since both panels listen on the same pins: move the jumpers back to the OLED, or take the TFT's CS off GPIO 10 so its pull-up deselects it.

### Simulator

`make sim-setup` builds Espressif's QEMU with [sim/qemu.patch](sim/qemu.patch). The patch adds working GPIO output registers, an I2S0 receiver with DMA for the PDM mic, an I2S1 transmitter with DMA for the speaker, and a bridge to Python. It also fixes a QEMU bug that sent a stray command byte before every SPI transfer, which byte-swapped the OLED's pixels, and holds each SPI transfer busy for the bits it clocks out at the programmed rate, so a full OLED frame takes about 18 ms at 16 MHz as it does on the bus.

QEMU counts time by instructions (4 ns each, close to the ESP32's 240 MHz) instead of following the Mac's clock. The bridge sends pin changes, SPI bytes, and serial output to Python in order, and every emulated millisecond it stops and waits. Python answers with any serial keys or mic audio due at that moment, then lets it continue. Tests wait on emulated time, so the same inputs give the same run: `check_breadboard.py` runs twice and requires identical serial output and identical frames. The checks run as fast as the Mac allows; `make sim` and `make sim-voice` pace emulated time to the wall clock. QEMU emulates no Wi-Fi radio, so the simulated board uses QEMU's OpenCores Ethernet model, and QEMU's user networking sends its traffic through the Mac. The simulator images build [radio_sim.cpp](firmware/main/radio_sim.cpp) in place of the Wi-Fi radio: its scan finds Home (WPA2, -48 dBm), eduroam (enterprise, -60 dBm), Sudarshan’s iPhone (WPA2, -55 dBm), Cafe Guest (open, -70 dBm, behind a captive portal) and Far Away (WPA2, -88 dBm), and a join with the right password (`correct horse`, or `purdue` with any identity on eduroam) brings up the Ethernet model, while a wrong one, an unknown name or the wrong kind of security gets the disconnect reasons a real radio sends. Real images keep the real radio.

QEMU boots the exact image `make flash` writes. Python plays the parts on the breadboard: an SSD1351 that decodes the Adafruit library's SPI commands into display memory, and a mic that feeds PCM into the slot set by `slot` in `board.toml`. The host talks to the emulated serial port the same way it would talk to the board.

`make sim-check` runs the display, microphone, device, resource, and cloud checks against the normal image, and checks speaker output in both the dedicated and normal images:

- [check_breadboard.py](scripts/check_breadboard.py): two identical runs; the idle orb is drawn; a 440 Hz tone on the mic's slot reaches the meter within 5% RMS; the other slot stays silent; the orb grows and brightens while it hears sound; the panel runs at about 33 fps.
- [check_mic.py](scripts/check_mic.py): Hypothesis generates stereo audio for each channel. The streamed output must match an independent DC-filter calculation within one step, replay identically, and start clean after a muted turn. Failures are shrunk and saved for replay.
- [check_display.py](scripts/check_display.py): all six state colors, a blank panel on mute, a centered orb that fits the panel, smooth breathing, and 15 generated state sequences. It saves a frame to `.local/display-listen.png`.
- [check_speaker.py](scripts/check_speaker.py): a full second of 440 Hz stereo output through I2S1 DMA in the dedicated and normal firmware, followed by silence; checks channel agreement, frequency, and amplitude, then saves `.local/speaker.wav`. Run it alone with `make sim-check SIM_CHECKS=speaker`.
- [check_onboarding.py](scripts/check_onboarding.py): the web app's whole setup over the simulated phone, once at ATT MTU 23 and once at 256: `hello`, `scan` with the 5 s link timeout, `link`, a wrong password, an unknown network, a weak one and a rejected enterprise sign-in, each reported within 15 s, a line over 767 bytes, the captive portal keeping setup open, the right password ending setup online, the cloud socket's bearer matching the linked token's SHA-256, `revoked` with close 4401 erasing only the token, relinking, a `setup` frame keeping Wi-Fi, `networks`, `forget`, an enterprise join and `erase`. It fails if a password, identity or token reaches serial.
- [check_resources.py](scripts/check_resources.py): while listening to a tone, the firmware's `slate.perf` report must show a frame (render plus SPI) within 30 ms, each 20 ms audio block processed in time, at least 32 KB of heap left with a 16 KB free block, and 512 bytes of stack left in every task.

`make sim-tft-check` runs the 2.0 inch TFT image in the simulator. It builds `sim-tft`: the S3 image's TFT code, `tft.cpp`, the same `display.cpp` layout and the same Adafruit ST7789 library, compiled for the simulator's ESP32 with the TFT on the OLED's pins and 4 MB of emulated PSRAM for the frame buffer. `env:sim` is unchanged. Python plays an ST7789 built from the Sitronix datasheet. It decodes commands under D/C and CS, honors reset timing, keeps the 240x320 panel memory, applies MADCTL rotation, mirroring and RGB or BGR order, inversion and big-endian RGB565, and shows the glass in the landscape that Adafruit's rotation 1 is written for. A command it does not model, a wrong parameter count, a write past panel memory or a command sent too soon after reset prints as `slate.st7789:`. The check compares every frame with `display.cpp` compiled on the Mac: the orb in all six states, the `b` color bars pixel for pixel at every `k` clock, `set_orb`, three lines of `show_text`, and clearing. It also measures the frames themselves: the idle orb's lit pixels must be centered on the screen's true center within 1 pixel, the frame after `show_text` or clearing must move the orb in one push with nothing left behind, each text line must be centered, the orb must stay at least 8 pixels clear of the text at the largest radius, and the color bar screen's labels must be centered with even corner margins. It measures frames per second and bytes per frame, confirms that only the orb box and the text strip are pushed, and shows what a wrong MADCTL, inversion off, swapped wires, an unwired CS and missing PSRAM look like. With `.local/cloud.json` it ends with a voice turn against the deployed app. Frames and `report.md` go to `.local/tft-sim`, or `ARGS="--out <dir>"`. The simulator cannot show the S3's own SPI controller, signal quality on the jumpers, the backlight or the real wiring. `make sim PANEL=tft` opens the browser view on the TFT, and the Display section switches between the two panels.

QEMU runs the same 520 KB SRAM map, the WROOM-32's 4 MB flash, and no PSRAM outside the TFT image, so heap and stack limits are the real ones. Its CPU is not cycle-accurate: every instruction costs 4 ns, with no flash cache misses or wait states. `make bench CALIBRATE=1` runs the same workload on the board and in QEMU and writes the hardware/QEMU timing ratios to `firmware/sim_calibration.toml`; the simulator check scales its timings by those ratios. Until then it reports timing as uncalibrated. `make bench` applies the same budgets to the board's own report.

`make sim` serves a breadboard view at [localhost:8010](http://127.0.0.1:8010). It draws the board and parts from `board.toml` with the wiring checker's warnings, animates each wire when its pin toggles or SPI bytes flow, and shows the live panel and the serial console. You can type keys, switch states, play a 440 Hz tone into the mic, or stream your computer's microphone into it. Click **Enable speaker audio** to hear firmware output through your computer, or **Test speaker output** to capture and play the full test tone. Speaker mute and volume are independent of mic input. Type `c` in the serial box to start or end a live call; the firmware streams the mic for the whole call and plays the call's speech on the speaker. Serial output goes to `.local/board-serial.log` and QEMU's own output to `.local/qemu.log`.

Speaker playback uses 16 kHz, 16-bit stereo PCM, resampled to your output device’s rate with bounded buffers. The test captures the complete tone before playback so slow emulation does not break it into beeps. `node tests/test_speaker_worklet.cjs` checks browser playback without audio hardware. QEMU checks DMA output; physical wiring, amplifier power, and I2S pin timing still need a hardware check. Rebuild with `make sim-setup` if your QEMU predates speaker support.

To send audio through the simulated firmware, the cloud agent, and the real speech services, run:

```sh
make sim-voice
```

`make profile WHAT=live` compares live calls with push to talk on the simulated firmware: the time from the end of the spoken question to Slate's first sound and to its answer, and, with "Wait, stop." spoken over a longer answer, how long Slate keeps talking. `ARGS="--echo 0.6"` adds the speaker echo. `make profile WHAT=cost` runs the same 15-turn conversation through both and prices it; run the service with `SLATE_PROFILE=1` for the speech-model timings. Both use the deployed service, or `ARGS="--api-url http://127.0.0.1:8000"` for one on the Mac, which the firmware reaches at 10.0.2.2. Results go to `experiments/progress.jsonl`.

Pass `INPUT=path/to/speech.wav` to use a different recording. The WAV must be 16-bit at 16, 24, or 48 kHz and at most 119 seconds. A stereo WAV fills both mic slots; a mono WAV fills the board's mic slot. `--channel` on the underlying Python command picks left (default), right, or mix. The command boots QEMU, waits for the firmware to connect to the cloud, plays the WAV into its mic model while holding listen, and prints the transcript, the reply, and how much speech the firmware received. Haptics are not started until their pins are confirmed.

The firmware plays reply speech on the MAX98357A. It sends its speaker rate in `hello`, and the cloud resamples CSM's 24 kHz speech to that rate. The firmware holds up to 250 ms of speech and starts playing once 160 ms has arrived, so short network delays do not cut the audio. `make sim-voice` saves what the simulated speaker pins carried to `.local/reply.wav`. In `make sim`, click **Enable speaker audio**, then **Use my microphone**, to talk to the full agent and hear it answer through the simulated amplifier.

### Bench

`make bench` flashes the board and runs the hardware version of the simulator checks over USB serial. It steps through all six states, reads the frame rate the board reports, records a second of background sound, then plays a 440 Hz tone through the Mac's speaker. The mic's streamed audio must be at least three times louder than the background, and 440 Hz must be at least ten times stronger than 300 Hz, 600 Hz, 1 kHz, and 2 kHz. Put the board near the speaker and turn the volume up. The script cannot see the panel, so check by eye that the orb changes color with each state. Serial output goes to `.local/bench-serial.log`.

To run the same turn on the real board after `make provision`, add `--port`; the Mac plays the WAV aloud and the board streams what its mic hears over Wi-Fi:

```sh
MODAL_PROFILE=sudarshan-1 uv run python -m slate.voice firmware .local/voice-check.wav --port /dev/cu.usbserial-2120
```

[Proposal](https://docs.google.com/document/d/1dz02PJORUFB1m--cltmt9tKI_VPXVcO9dAPNODxkFbo/edit) · [Work split](https://notes.granola.ai/t/a576ba7f-ef74-42ac-b631-dfefc260f884-008umkv4)
