# Slate First-Time Setup End-to-End User Simulation Report (usim-setup)

Date: December 1, 2026
Branch: `wip/u-sim-setup` (integration baseline `f22e3d1` + isolated experiment speech volumes `497c43f`)
Experiment app: `slate-usim-setup` (Modal profile `sudarshan-1`, cleaned up and verified stopped)
Requirements audited: PLRR-7, PLRR-8, PLRR-12, PLRR-13, SUB-2.1, SUB-2.4

## Executive Summary

- Baseline unit, web, and BLE/onboarding QEMU checks passed (52/52 Python tests, 99/99 web Node tests after build, `check_ble_setup.py`, `check_onboarding.py`), while `scripts/check_portal.py` failed on `f22e3d1` due to a real heap exhaustion and task watchdog crash during setup hotspot join/claim.
- Path A (BLE setup) and Path B (USB serial setup) completed end to end on QEMU against live `slate-usim-setup` all the way to natural-voice spoken answers (verified San Francisco local time + weather after Home location save on Path A, and arithmetic answer on Path B).
- Path C (Setup hotspot captive portal + one-time claim code) crashed QEMU with OOM (`heap_free=9656`, `heap_min=2508`) on both live HTTPS and local HTTP when BLE and the portal HTTP server ran together. Independently verifying the live Modal claim-code routes (`POST /api/devices/claims`, `POST /api/devices/claim`, replay `410`, relink `202 needs_replace` + `confirm`, and first spoken answer on QEMU) passed.
- Live Modal WebSocket testing proved two P0 integration blockers on `f22e3d1` and four P1 firmware/web/privacy bugs, including a real-hardware PLRR-12 NVS persistence gap in `radio_wifi.cpp` and a stale Home device list bug in the web app after removing a Slate.

## 1. Baseline & Path / Failure Matrix

| Area / Scenario | Outcome | Key Evidence |
| --- | --- | --- |
| Python onboarding unit tests (52 tests) | PASS (52/52) | `logs/baseline-py-tests.log` |
| Web Node tests (99 tests) | PASS (99/99 post-build; 97/99 pre-build) | `logs/baseline-web-tests.log` |
| `scripts/check_ble_setup.py` | PASS | 40 bursts, 36 packed commands, stalled radio recovery (`logs/baseline-check-ble-setup.log`) |
| `scripts/check_onboarding.py` | PASS | MTU 23 & 256, fail-fast 2.0 to 4.5 s, portal, revoked (local WS), relink, setup frame, eduroam, 5 min idle close, erase (`logs/baseline-check-onboarding.log`) |
| `scripts/check_portal.py` | **FAIL (P0-1)** | QEMU OOM + `task_wdt` reboot during portal join/claim (`logs/baseline-check-portal.log`) |
| Path A: BLE setup -> Home -> First spoken answer | PASS | Passkey pairing, Unicode SSID `Sudarshan’s iPhone`, BLE stopped, SF home saved, spoken answer: "It’s 1:40 PM in San Francisco. Outside, it’s mostly sunny and 62 degrees Fahrenheit." (6.36 s speaker audio, `logs/e2e-path-a-ble-serial.log`) |
| Path B: USB Serial setup -> First spoken answer | PASS (with P2-1 overflow gap) | Joined `Home`, BLE stopped, spoken answer: "Seven plus five is twelve." (2.07 s speaker audio, `logs/e2e-path-b-serial.log`) |
| Path C: Setup hotspot portal + claim code -> First answer | **FAIL on QEMU (P0-1)** / PASS on live claim API | QEMU crashed on OOM (`logs/e2e-path-c-https-oom-crash.log`); live claim API redeemed (200), replay rejected (410), relink `needs_replace` (202) + confirm (200), spoken answer: "Seven plus five is twelve." (`logs/e2e-path-c-live-claim.log`) |
| Wrong Wi-Fi password | PASS | Firmware fail-fast 4.31 s (`wrong_password`), clear web UI message (`screenshots/desktop-09-wifi-wrong-pw.png`) |
| Missing / hidden / weak-signal SSID | PASS | `not_found` in 2.26 s, `weak_signal` in 4.48 s, manual `Other network` entry works (`screenshots/phone-05-wifi-other.png`) |
| eduroam enterprise rejection & rejoin | PARTIAL (**P1-3**) | Wrong password `rejected` (1.88 s), domain without CA refused, valid rejoin works; real-hardware `radio_wifi.cpp` leaks stale CA/domain across retries. Live `cat.eduroam.org` has no `purdue.edu` entry (`screenshots/desktop-10-wifi-eduroam.png`) |
| Unicode curly-apostrophe phone hotspot | PASS | `Sudarshan’s iPhone` joined cleanly over BLE and web UI |
| Phone with no Bluetooth (iOS Safari / Firefox) | PASS | No dead-end; promotes primary solid `Set up over Slate Wi-Fi` pill (`screenshots/phone-03-nobt-connect.png`) |
| Relink already-linked hardware ID & claim replay | PASS | BLE `409 already_linked` -> `replace=true` `200`; Portal `202 needs_replace` -> `confirm` `200`; claim replay `410` (`screenshots/phone-15-relink-confirm.png`) |
| Remove device (`DELETE /api/devices/{id}`) | **FAIL on live Modal `f22e3d1` (P0-2)** | Direct local WS 4401 works; on live Modal `f22e3d1`, close 4401 becomes 1000 so firmware logs `kept the token; the revoke ended with close 1000` in a loop. Fixed on `origin/fix/socket-refusal-4401`. Also triggers **P1-2** stale Home UI. |
| Reopen setup (`{"type":"setup"}` & BOOT 5 s) | PASS (server) / CODE ONLY (BOOT 5 s) | Server `setup` frame keeps Wi-Fi and token; BOOT 5 s hold is `#ifdef SLATE_BOARD_S3` only with zero automated tests |
| Home location (valid, misspelled, offline, skip) | PASS (minor P2-4) | Valid SF sets timezone + weather; `Xyzzyplughville` shows clear error; offline disables inputs/Save and leaves Skip enabled (`screenshots/phone-07..10-*.png`) |
| Security & NVS privacy (PLRR-12) | PASS (serial + sim NVS) / **FAIL real-HW NVS (P1-1)** | Zero secrets in serial logs; sim NVS holds only `slate-cloud` Wi-Fi + token and empties on `erase`; real-HW `radio_wifi.cpp` leaves `WiFi.persistent(true)` enabled so SoftAP password writes to `nvs.net80211` |
| Desktop (1280x800) & Phone (390x844) Browser UX | PASS layout / 1 P1 + 3 P2 bugs | 0 horizontal overflows, 0 touch targets < 44px, 0 uncaught JS errors across 32 captures; found P1-2, P2-2, P2-3, P2-4 |

## 2. Ranked User-Visible Bugs and Gaps

### P0 (Blockers)

1. **P0-1: Setup hotspot portal crashes ESP32 with OOM + Task Watchdog reboot (`check_portal.py` fails on `f22e3d1`)**
   - **Root cause**: `firmware/main/portal_setup.cpp:857-899`, `firmware/main/cloud.cpp:1287-1288,1544`.
   - **Details**: Starting the portal HTTP server while NimBLE (`ble_setup_start`), OpenETH, OLED, and audio buffers remain active leaves only `heap_free=9656` bytes (`heap_min=2508`, `heap_block=5876` during join) on `sim`. During `join_succeeded()` and `portal_http_post()`, internal heap drops to zero, `opencores.emac: no mem for receive buffer` floods CPU 0, and `task_wdt` aborts and reboots the device after 5 s. Occurs on both live Modal HTTPS and local HTTP (`scripts/check_portal.py`). On ESP32-S3 (`WIFI_AP_STA` + NimBLE + `httpd` + `dns_task` + mbedTLS `esp_http_client`), internal SRAM contention during HTTPS claim redemption is also high unless BLE stops before `portal_http_post()` or TLS uses PSRAM.
   - **Evidence**: `experiments/usim/setup/logs/baseline-check-portal.log`, `experiments/usim/setup/logs/e2e-path-c-https-oom-crash.log`.

2. **P0-2: Removing a device on live Modal `f22e3d1` never erases its token or reopens setup**
   - **Root cause**: `server/slate/voice/routes.py:94-103`, `server/slate/access/routes.py:322-326,367-370,441-442`, `firmware/main/cloud.cpp:808-809`.
   - **Details**: On `f22e3d1` (without `origin/fix/socket-refusal-4401`), Modal's WebSocket relay turns close `4401` into `1000` (and turns missing/unknown token pre-accept refusals into HTTP `500`). Firmware requires `code == 4401` to erase the token; it logs `slate.cloud: kept the token; the revoke ended with close 1000` and loops forever across reboots, preventing the user from re-onboarding the device without a manual 5 s BOOT hold. Additionally, `routes.py:322-326` and `routes.py:367-370` close stale sockets on relink with `4401` without sending `{"type":"revoked"}` first. Merging `origin/fix/socket-refusal-4401` resolves the Modal relay close-code stripping and 500 refusal path.
   - **Evidence**: `experiments/usim/setup/e2e_sim_results.json` (`socket_refusal_probe`, `path_a_ble.steps.remove_device_live_modal`), `experiments/usim/setup/logs/e2e-path-a-ble-serial.log`.

### P1 (High Priority)

3. **P1-1: Real-hardware PLRR-12 violation: `radio_wifi.cpp` persists SoftAP password and STA Wi-Fi into `nvs.net80211` and `erase` does not clear it**
   - **Root cause**: `firmware/main/radio_wifi.cpp:48-51,126,193-206`, `firmware/main/cloud.cpp:1705-1719`.
   - **Details**: Arduino-ESP32 initializes `WiFiGenericClass::_persistent = true` (`WiFiGeneric.cpp:383`), selecting `WIFI_STORAGE_FLASH`. Unlike `bringup.cpp:124`, `radio_wifi.cpp` never calls `WiFi.persistent(false)`. On real ESP32-S3 hardware, `WiFi.softAP(ssid, password, 1, 0, 2)` writes the temporary 8-digit SoftAP password to ESP-IDF's `nvs.net80211` namespace in flash (violating PLRR-12's RAM-only requirement), and `erase_everything()` only clears `"slate-cloud"`. Fix: call `WiFi.persistent(false)` before any `WiFi.mode`/`begin`/`softAP` call and erase `nvs.net80211` on `erase`.

4. **P1-2: Stale Home device list after removing or adding a Slate via SPA navigation**
   - **Root cause**: `web/src/App.tsx:77,160,229`, `web/src/pages/Home.tsx:14,31`, `web/src/pages/DevicePage.tsx:73-77`.
   - **Details**: `App` caches `bootDevices` from `api.bootstrap()` and passes `initialDevices={bootDevices}` every time `<Home>` mounts. `Home.tsx:31` checks `if (!initialDevices) load()`, skipping `api.devices()` whenever `initialDevices` is truthy. When `DevicePage.forget()` calls `api.forget(id)` (publishing the `"devices"` event while `<Home>` is unmounted) and sets `location.hash = '#/'`, `<Home>` remounts with stale `bootDevices` and displays the removed Slate as `"1 SLATE 1 ONLINE"` until a hard reload. The reverse occurs after adding the first Slate when `bootDevices` was `[]`.
   - **Evidence**: Live browser reproduction on `slate-usim-setup` (`screenshots/phone-16-remove-confirm.png`; `GET /api/devices` returned `[]` while Home rendered `Slate-334A Online`).

5. **P1-3: Enterprise Wi-Fi (`eduroam`) leaks stale CA certificate and server domain across failed retries**
   - **Root cause**: `firmware/main/radio_wifi.cpp:87-122`.
   - **Details**: `sign_in_enterprise()` only calls `esp_eap_client_set_ca_cert()` when `login.ca_length > 0` and `esp_eap_client_set_domain_name()` when `*login.domain != 0`, and never calls `esp_eap_client_clear_ca_cert()` or `esp_eap_client_set_domain_name(nullptr)` before reconfiguring. Retrying without a CA cert or server domain after a failed enterprise attempt keeps validating against the stale cert/domain.

6. **P1-4: Captive portal closes 600 ms after claim completion, racing phone status polling**
   - **Root cause**: `firmware/main/cloud.cpp:1576,1612,1949-1955`, `firmware/main/portal_setup.cpp:222-250`.
   - **Details**: `portal_finish_at = (millis() + 600) | 1` stops the portal HTTP server and SoftAP 600 ms after setting `done` or `needs_replace` if no `/api/status` poll arrives in time. For `needs_replace`, missing the poll causes the browser's catch block to show generic `"Return to the Slate app"` rather than `"Confirm relink in the Slate app"`. Giving 3 to 5 s (while still shortening to 50 ms once `portal_done_acked` fires on the first status read) eliminates the race.

### P2 (Medium / Polish)

7. **P2-1: USB Serial overlong setup command (>767 bytes) never emits `slate.setup: error length`**
   - **Root cause**: `firmware/main/main.cpp:245-248`. Logs `slate.net: provisioning command too long` instead of calling `ble_setup_status("error length")`, causing Web Serial clients to hang until timeout (`e2e_sim_results.json` `serial_overflow_check`).

8. **P2-2: Change Wi-Fi (`/device/:id/wifi`) renders two competing solid primary pills when online**
   - **Root cause**: `web/src/pages/Setup.tsx:697-718`. Both `Open setup on Slate` and `Pair Bluetooth` use `pill solid`; users have no visual cue to open setup first, and `"Change Slate-334A's Wi-Fi"` wraps awkwardly as `"Wi-\nFi"` at 390 px (`screenshots/phone-13-change-wifi.png`, `desktop-14-change-wifi.png`).

9. **P2-3: Doubled error phrasing on invalid or used SignIn invite links**
   - **Root cause**: `web/src/pages/SignIn.tsx:28` + `server/slate/access/devices.py:86,90,92,94`. Produces `"That setup link didn’t work: That setup link was already used"` (`screenshots/desktop-02-signin-invalid.png`, `desktop-03-signin-used.png`).

10. **P2-4: Minor setup UI polish and test coverage items**
    - `web/src/pages/Setup.tsx:610`: Says `"Slate-334A found these networks."` while still `"Looking for networks…"` (`screenshots/desktop-07-wifi-scan.png`).
    - `web/src/setup/HomeStep.tsx:181-182`: Prior city-not-found error stays visible under `"Needs internet"` when going offline (`screenshots/phone-09-home-offline.png`).
    - `web/src/setup/WifiStep.tsx:156`: Enterprise Advanced silently drops `serverDomain` when `ca` is absent instead of showing a validation message.
    - `server/slate/access/eduroam.py`: Live `cat.eduroam.org` directory has no `purdue.edu` entry (only `Purdue University North Central`); Purdue West Lafayette demos should document manual CA upload or hotspot fallback (`screenshots/desktop-10-wifi-eduroam.png`, `desktop-10b-wifi-eduroam-search.png`).
    - `firmware/main/main.cpp:119-157`: BOOT 5 s hold (`read_boot_button`) is S3-only with zero automated tests and should be tested on physical hardware.

## 3. Cleanup Confirmation

- Stopped all experiment Modal apps using `modal app stop -y` (never `modal container stop`): `slate-usim-setup`, `slate-usim-setup-stt`, `slate-usim-setup-tts`, `slate-usim-setup-browser`.
- Deleted `/hermes/auth.json` from `slate-usim-setup-hermes` after all apps stopped and verified absent via `modal volume ls`.
- Verified live `slate-hermes` `/hermes/auth.json` SHA-256 prefix is unchanged (`b21cd672dbf7` before and after).
- Removed temporary local auth and cookie files from `/tmp/usim-setup-scratch/`.
