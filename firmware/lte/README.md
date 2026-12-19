# LTE feasibility on Slate

**Use the [receive-only scanner](SCANNER.md) for field measurements. Keep voice on Wi-Fi.** The PCB uses the ESP32-S3-WROOM-1-N16R8 with a built-in PCB antenna, 16 MiB flash and 8 MiB octal PSRAM. The [NoModem board](https://github.com/jonathanmuller/NoModem/blob/c47d28d62d4e1b0a96826e987c8fd857d81acecb/docs/getting-started.md) has a connector. Reception depends on local bands and antenna response.

## What fits

The PCB samples mono audio at 16 kHz. Each 20 ms frame has 320 signed 16-bit samples. The encoder in [cloud.cpp](../main/cloud.cpp) uses Opus VoIP at complexity 3 and targets 24,000 bits/s. That averages 60 bytes per frame before framing. A masked WebSocket adds at least six bytes per frame, bringing the target to 26,400 bits/s before TLS, TCP and IP. The [voice service](../../server/slate/voice/session.py) decodes Opus and resamples replies. The device receives 16-bit mono PCM at 16 kHz, or 256,000 bits/s, with 160 ms of speaker prebuffer and two seconds of buffering.

[NoModem on 10 MHz](https://github.com/jonathanmuller/NoModem/blob/c47d28d62d4e1b0a96826e987c8fd857d81acecb/docs/sockets.md) reports 0.4 to 2 seconds per small uplink packet. MTU is 80 bytes. With 40 bytes of TCP payload per packet, that implies 160 to 800 bits/s if sent serially, ignoring retries, acknowledgments and link loss. A single typical 20 ms frame needs two segments. One second of microphone audio alone needs at least 75 segments, or 30 to 150 seconds at that pace. Links typically last about 20 uplinks or a minute before a fresh sign-in. Even 52-byte UDP payloads give just 208 to 1,040 bits/s by the same estimate.

These are estimates from packet times. No sustained download rate or ping benchmark is published. The [illustrative log](https://github.com/jonathanmuller/NoModem/blob/c47d28d62d4e1b0a96826e987c8fd857d81acecb/README.md) shows 6.117 seconds to IP, a 1.538 second UDP request and response and a 2.337 second TCP connect and exchange. Those are different from a ping. TLS alone is impractical upstream. A lost socket ends Slate's live call. The 20 MHz experiment has no socket interface.

## Memory and scheduling

Measured release binaries for the PCB. Sizes in bytes. IRAM includes vectors and alignment through the end of the instruction region. Static DRAM sums data and BSS. Dummy sections alias memory and are excluded.

| Application | Image on flash | IRAM | Static DRAM | Static PSRAM |
|---|---:|---:|---:|---:|
| Current Wi-Fi | 2,248,992 | 103,424 | 65,888 | 0 |
| Wi-Fi and disabled LTE interface | 2,250,544 | 103,424 | 66,072 | 0 |
| Receiver alone | 309,232 | 51,456 | 40,927 | 0 |

Both voice builds use Arduino 3.3.12 with IDF 5.5.5. The scanner uses IDF 6.1.1, DIO, 80 MHz flash and no PSRAM. Each app slot is 6 MiB. A full modem with Slate has not been built.

The two voice builds allocate PSRAM at runtime. Named requests total 249,056 bytes before allocator and queue overhead. The Opus stack and input queue take 32,768 and 32,000 bytes. The 100 cloud events take 64,800 bytes. Playback takes 64,000 bytes. Wake audio, features and stack take 32,000, 1,600 and 12,288 bytes. Preroll requests 9,600 bytes with an ordinary heap fallback. The microphone stream requests 32,000 more bytes from the default allocator. The wake model is 61,496 bytes, with an optional internal copy and 32,768 plus 1,024 bytes for its arenas. Measure actual heap with the serial performance logs.

The SDR takes the Wi-Fi radio directly. It reserves 196,608 bytes of on-chip memory from 0x3fcb0000 to 0x3fce0000. In the disabled interface build BSS ends at 0x3fcad618, only 10,728 bytes below the first reserved bank. That gap describes static placement, not total free heap. External PSRAM cannot replace the radio banks. Upstream reports about 37 KB minimum free internal heap in its socket example.

The LTE task needs core 1 continuously at 240 MHz with a 1 kHz tick. A second worker uses core 0. Subframes take 1 ms and answers are due in 4 ms. Slate pins Opus, wake and the Arduino loop to core 1, and the cloud task to core 0. Registering a second interface is possible. Running both radios concurrently is unsupported. A real switch would need exclusive radio ownership, task changes, new sockets and a way back to Wi-Fi. NoModem publishes no measured board current and lacks power saving. Measure USB voltage, mean current and peaks separately during idle, scan and lock. Those numbers cannot predict connected LTE consumption.

## What the branch exercises

The standard build keeps its existing source list. Only the optional target defines SLATE_LTE. After 30 seconds offline with provisioned Wi-Fi, outside setup and joins, the cloud task tries once per outage. It creates NoModem's actual LTE_DEF interface and calls the disabled start path. The expected result is ESP_ERR_NOT_ALLOWED. The interface stays down and Wi-Fi retries continue. A restored IP rearms the attempt. The generated driver excludes the radio task and SIM handling and rejects all outgoing LTE traffic. No setting can enable a connection in this build.

Host prerequisites are uv, a C and C++ compiler, and FFTW single-precision development files. Run the PlatformIO builds before activating IDF. Use a Linux shell at the repository root.

```sh
make firmware FIRMWARE_ENV=slate-s3-pcb
make firmware FIRMWARE_ENV=slate-s3-pcb-lte
bash firmware/lte/host.sh
```

Activate ESP-IDF v6.1.1 with its ESP32-S3 toolchain and Espressif qemu-xtensa installed, then run

```sh
bash firmware/lte/scanner.sh
bash firmware/lte/emulator.sh
mkdir -p .local
bash firmware/lte/package.sh "$PWD/.local/Slate-Receiver"
```

The scanner build checks object files and linked symbols for SDR transmit entry points. Espressif's radio library still contains a transmit control routine used to turn transmission off. The host uses FFTW. QEMU runs the S3 FFT kernels and real lwIP, routes console output to UART and adapts the IDF 5 receive callback to IDF 6. Both detected 30 synthetic cells with zero errors and zero false detections in 10 noise bursts. Three rejected starts in QEMU left the selected Wi-Fi station interface unchanged, with a 696-byte internal heap delta after each start. No Wi-Fi association, radio reception, hardware timing, physical USB write or power measurement is implied.

## Lab and licensing

Only an authorized, shielded lab with a cabled RF connector, attenuation, a compatible 10 MHz band 1 test cell, its core network and an approved test subscriber profile could test attachment. The present PCB has no antenna connector. Use a connector-equipped S3 in the lab. Purdue's [XG Center](https://engineering.purdue.edu/XGC) and [RF lab](https://polytechnic.purdue.edu/facilities/radio-frequencyhigh-frequency-lab) are leads. Confirm equipment, isolation and authorization directly with the lab.

Slate has no repository-wide license granting redistribution under AGPL. Public visibility alone does not grant those rights. Keep the receiver independent. Do not distribute combined firmware without rights from the relevant contributors and a dependency license check, including the vendor libraries. Distribution requires the applicable notices and corresponding source, including build scripts. A modified AGPL program that supports remote interaction must offer its source to those users. An independent service speaking a standard socket protocol does not automatically become AGPL. See [sections 5, 6 and 13](https://www.gnu.org/licenses/agpl-3.0.html).
