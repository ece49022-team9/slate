import re
import sys
import tempfile
import unittest
from pathlib import Path

import serial
from hypothesis import given, settings
from hypothesis import strategies as st
from slate.board import ROOT, load

sys.path.insert(0, str(ROOT / "scripts"))
import check_pcb  # noqa: E402

FIRMWARE = ROOT / "firmware/main"
LITERAL = re.compile(r'"((?:[^"\\]|\\.)*)"')

ESPTOOL_GOOD = """esptool v5.1.0
Connected to ESP32-S3 on /dev/cu.usbmodem101:
Chip type:          ESP32-S3 (QFN56) (revision v0.2)
Features:           Wi-Fi, BT 5 (LE), Dual Core + LP Core, 240MHz, {psram}
Crystal frequency:  40MHz
USB mode:           USB-Serial/JTAG
MAC:                f4:12:fa:00:00:01

Flash Memory Information:
=========================
Manufacturer: c8
Device: 4018
Detected flash size: 16MB
Hard resetting via RTS pin...
""".format(psram="Embedded PSRAM 8MB (AP_3v3)")


def firmware_format(source: str, prefix: str) -> str:
    text = (FIRMWARE / source).read_text()
    start = text.index('"' + prefix)
    end = start
    pieces = []
    for match in LITERAL.finditer(text, start):
        between = text[end : match.start()]
        if pieces and between.strip():
            break
        pieces.append(match.group(1))
        end = match.end()
    return "".join(pieces).encode().decode("unicode_escape").rstrip("\n")


def render(source: str, prefix: str, *values) -> str:
    return firmware_format(source, prefix) % values


def good_log() -> list[str]:
    board, _ = load()
    tft = board["device"]["tft"]
    mic = board["device"]["mic"]
    speaker = board["device"]["speaker"]["pins"]
    describe = firmware_format("pdm.cpp", "%s min=")
    amp_on = "driven high, amp on"
    assert f'"{amp_on}"' in (FIRMWARE / "speaker.cpp").read_text()
    assert '? "flat" : "moving"' in (FIRMWARE / "pdm.cpp").read_text()
    return [
        "ESP-ROM:esp32s3-20210327",
        render(
            "main.cpp",
            "slate.boot: PCB image",
            board["device"]["led"]["pins"]["status"],
            "off",
        ),
        render(
            "speaker.cpp",
            "slate.speaker: MAX98357A",
            speaker["bclk"],
            speaker["lrclk"],
            speaker["din"],
            16000,
            512000,
            speaker["sd"],
            amp_on,
        ),
        render(
            "main.cpp", "slate.boot: %s PDM mic", board["mcu"], *mic["pins"].values()
        ),
        render("pdm.cpp", "slate.pdm: I2S0", *mic["pins"].values(), mic["sample_hz"]),
        render(
            "tft.cpp",
            "slate.boot: TFT on",
            *(tft["pins"][key] for key in ("clk", "data", "cs", "dc", "reset")),
            -1,
        ),
        render("tft.cpp", "slate.display: ST7789", 320, 240, 8, 26.67, 1),
        render(
            "pdm.cpp",
            "slate.mic.check:",
            describe % ("left", -812, 790, 41.3, "moving"),
            describe % ("right", -32768, -32768, 0.0, "flat"),
        ),
        "slate.state: 0",
        render("tft.cpp", "slate.oled: %lu", 66, 2000, 33.0),
    ]


class FakePort:
    def __init__(
        self,
        chunks: list[bytes | None],
        written: list[bytes],
        lines: list[tuple[str, bool]] | None = None,
    ):
        self.chunks = chunks
        self.written = written
        self.lines = lines if lines is not None else []

    def __setattr__(self, name, value):
        if name in ("dtr", "rts"):
            self.lines.append((name, value))
        object.__setattr__(self, name, value)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def write(self, data: bytes) -> int:
        self.written.append(data)
        return len(data)

    def read(self, size: int) -> bytes:
        chunk = self.chunks.pop(0) if self.chunks else b""
        if chunk is None:
            raise serial.SerialException(
                "device reports readiness to read but returned no data"
            )
        return chunk


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 0.01
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def replace(lines: list[str], prefix: str, line: str | None) -> list[str]:
    out = [other for other in lines if not other.startswith(prefix)]
    return out if line is None else out + [line]


class ParseTests(unittest.TestCase):
    def test_chip_passes_on_an_n16r8(self):
        ok, detail = check_pcb.chip(ESPTOOL_GOOD)
        self.assertTrue(ok, detail)
        self.assertIn("ESP32-S3 (QFN56)", detail)

    def test_chip_rejects_wrong_flash_missing_psram_and_wrong_chip(self):
        cases = {
            "flash is 8MB": ESPTOOL_GOOD.replace("16MB", "8MB"),
            "no embedded 8MB PSRAM": ESPTOOL_GOOD.replace(
                ", Embedded PSRAM 8MB (AP_3v3)", ""
            ),
            "expected an ESP32-S3": ESPTOOL_GOOD.replace(
                "ESP32-S3 (QFN56) (revision v0.2)", "ESP32-D0WD-V3 (revision v3.1)"
            ),
            "could not talk": "A fatal error occurred: Failed to connect to ESP32-S3",
        }
        for problem, output in cases.items():
            with self.subTest(problem=problem):
                ok, detail = check_pcb.chip(output)
                self.assertFalse(ok)
                self.assertIn(problem, detail)

    def test_mcu_report_from_the_bringup_image(self):
        line = (
            "slate.mcu: chip=ESP32-S3 rev=2 cores=2 flash=16777216 psram=8388608 "
            "free_heap=301000 free_psram=8300000"
        )
        fmt = firmware_format("bringup.cpp", "slate.mcu: chip=")
        self.assertEqual(
            fmt % ("ESP32-S3", 2, 2, 16777216, 8388608, 301000, 8300000), line
        )
        self.assertTrue(check_pcb.mcu(["noise", line])[0])
        bad = line.replace("psram=8388608", "psram=0")
        ok, detail = check_pcb.mcu([bad])
        self.assertFalse(ok)
        self.assertIn("psram=0 bytes", detail)
        self.assertFalse(check_pcb.mcu(["slate.test: m=MCU"])[0])


class BootLogTests(unittest.TestCase):
    def setUp(self):
        board, _ = load()
        self.frame_hz = board["device"]["tft"]["frame_hz"]
        self.slot = board["device"]["mic"]["slot"]
        self.log = good_log()

    def judge(self, lines):
        return (
            check_pcb.judge_display(lines, self.frame_hz),
            check_pcb.judge_mic(lines, self.slot),
            check_pcb.judge_amp(lines),
        )

    def test_good_log_passes_every_check(self):
        self.assertTrue(check_pcb.boot_complete(self.log))
        for ok, detail in self.judge(self.log):
            self.assertTrue(ok, detail)

    def test_script_expectations_match_the_firmware_lines(self):
        for key, text in check_pcb.expected_lines().items():
            with self.subTest(line=key):
                self.assertTrue(check_pcb.has(self.log, text), text)

    def test_each_missing_line_fails_its_check(self):
        cases = {
            "slate.boot: TFT on": 0,
            "slate.display: ST7789": 0,
            "slate.oled:": 0,
            "slate.pdm:": 1,
            "slate.mic.check:": 1,
            "slate.speaker: MAX98357A": 2,
        }
        for prefix, which in cases.items():
            with self.subTest(missing=prefix):
                lines = replace(self.log, prefix, None)
                self.assertFalse(check_pcb.boot_complete(lines))
                self.assertFalse(self.judge(lines)[which][0])

    def test_display_errors_and_slow_frames_fail(self):
        error = "slate.display: ERROR could not start SPI on the TFT pins"
        self.assertFalse(self.judge(self.log + [error])[0][0])
        slow = render("tft.cpp", "slate.oled: %lu", 40, 2000, 20.0)
        self.assertFalse(self.judge(replace(self.log, "slate.oled:", slow))[0][0])

    def test_mic_slots(self):
        describe = firmware_format("pdm.cpp", "%s min=")
        live = describe % ("left", -900, 900, 50.0, "moving")
        flat = describe % ("left", 0, 0, 0.0, "flat")

        def report(left, right):
            right = right.replace("left", "right", 1)
            line = render("pdm.cpp", "slate.mic.check:", left, right)
            return check_pcb.judge_mic(
                replace(self.log, "slate.mic.check:", line), "left"
            )

        ok, detail = report(flat, live)
        self.assertFalse(ok)
        self.assertIn("plugged into J3", detail)
        ok, detail = report(flat, flat)
        self.assertFalse(ok)
        self.assertIn("no mic answered", detail)
        ok, detail = report(live, live)
        self.assertTrue(ok)
        self.assertIn("cannot tell J3 from J4", detail)
        rails = describe % ("left", -32768, 32767, 20000.0, "moving")
        ok, detail = report(rails, flat)
        self.assertFalse(ok)
        self.assertIn("rail to rail", detail)
        ok, detail = report(live, flat)
        self.assertTrue(ok)
        self.assertIn("J4", detail)

    def test_amp_left_in_shutdown_or_failed_fails(self):
        amp = check_pcb.has(self.log, "slate.speaker: MAX98357A")
        released = amp.replace("driven high, amp on", "released to the board's bias")
        ok, detail = check_pcb.judge_amp(
            replace(self.log, "slate.speaker: MAX98357A", released)
        )
        self.assertFalse(ok)
        self.assertIn("stays shut down", detail)
        failed = "slate.speaker: initialize failed: ESP_ERR_INVALID_ARG"
        self.assertFalse(check_pcb.judge_amp(self.log + [failed])[0])


class ReaderTests(unittest.TestCase):
    @settings(max_examples=200, deadline=None)
    @given(st.data())
    def test_lines_survive_any_chunking_and_reconnects(self, data):
        payload = "".join(line + "\r\n" for line in good_log()).encode()
        cuts = sorted(data.draw(st.sets(st.integers(1, len(payload) - 1), max_size=40)))
        pieces = [
            payload[a:b] for a, b in zip([0, *cuts], [*cuts, len(payload)], strict=True)
        ]
        drops = data.draw(st.sets(st.integers(0, len(pieces)), max_size=3))
        sessions: list[list[bytes | None]] = [[]]
        for index, piece in enumerate(pieces):
            if index in drops:
                sessions[-1].append(None)
                sessions.append([])
            sessions[-1].append(piece)
        written: list[bytes] = []
        opened = iter(sessions)
        clock = Clock()

        def opener(port):
            self.assertEqual(port, "/dev/cu.usbmodem101")
            return FakePort(next(opened, []), written)

        lines = check_pcb.read_lines(
            "/dev/cu.usbmodem101",
            60,
            check_pcb.boot_complete,
            None,
            opener=opener,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(lines, good_log())
        self.assertEqual(written, [])

    def test_resends_the_command_until_answered(self):
        clock = Clock()
        written: list[bytes] = []
        answer = b"slate.mcu: chip=ESP32-S3 rev=2 cores=2 flash=16777216 psram=8388608 "
        chunks: list[bytes | None] = [b""] * 400 + [
            answer + b"free_heap=1 free_psram=2\n"
        ]
        lines = check_pcb.read_lines(
            "p",
            30,
            lambda seen: check_pcb.mcu(seen)[0],
            b"!mcu status\n",
            opener=lambda port: FakePort(chunks, written),
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertTrue(check_pcb.mcu(lines)[0])
        self.assertGreaterEqual(len(written), 2)
        self.assertEqual(set(written), {b"!mcu status\n"})

    def test_resets_once_into_the_app_even_across_reconnects(self):
        clock = Clock()
        toggles: list[tuple[str, bool]] = []
        payload = "".join(line + "\n" for line in good_log()).encode()
        sessions = iter([[payload[:50], None], [payload[50:]]])
        lines = check_pcb.read_lines(
            "p",
            30,
            check_pcb.boot_complete,
            None,
            True,
            opener=lambda port: FakePort(next(sessions), [], toggles),
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(lines, good_log())
        self.assertEqual(toggles, [("dtr", False), ("rts", True), ("rts", False)])

    def test_gives_up_at_the_deadline_when_the_port_never_appears(self):
        clock = Clock()

        def missing(port):
            raise serial.SerialException("could not open port")

        lines = check_pcb.read_lines(
            "p",
            5,
            check_pcb.boot_complete,
            None,
            opener=missing,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertEqual(lines, [])
        self.assertGreaterEqual(clock.now, 5)


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.commands: list[list[str]] = []
        self.log_path = check_pcb.LOG
        check_pcb.LOG = (
            Path(self.enterContext(tempfile.TemporaryDirectory())) / "pcb-check.log"
        )

    def tearDown(self):
        check_pcb.LOG = self.log_path

    def runner(self, outputs):
        def run(command):
            self.commands.append(command)
            return outputs.pop(0)

        return run

    def test_full_run_flashes_bringup_then_pcb(self):
        mcu_line = (
            "slate.mcu: chip=ESP32-S3 rev=2 cores=2 flash=16777216 psram=8388608 "
            "free_heap=301000 free_psram=8300000"
        )
        reads = [[mcu_line], good_log()]
        sends = []

        def read(port, seconds, done, send, reset):
            sends.append((send, reset))
            lines = reads.pop(0)
            self.assertTrue(done(lines))
            return lines

        report = check_pcb.check(
            "/dev/cu.usbmodem101",
            check_pcb.STEPS,
            check_pcb.Report(),
            run=self.runner([(0, ESPTOOL_GOOD), (0, ""), (0, "")]),
            read=read,
        )
        self.assertTrue(report.ok, report.results)
        self.assertEqual(
            [result.name for result in report.results],
            [
                "chip",
                "bringup flash",
                "bringup report",
                "pcb flash",
                "pcb image",
                "display",
                "mic",
                "amp",
            ],
        )
        self.assertEqual(
            self.commands[0][-3:], ["--port", "/dev/cu.usbmodem101", "flash-id"]
        )
        self.assertEqual(
            self.commands[1:],
            [
                [
                    "make",
                    "flash",
                    "FIRMWARE_ENV=slate-s3-bringup",
                    "PORT=/dev/cu.usbmodem101",
                ],
                [
                    "make",
                    "flash",
                    "FIRMWARE_ENV=slate-s3-pcb",
                    "PORT=/dev/cu.usbmodem101",
                ],
            ],
        )
        self.assertEqual(sends, [(b"!mcu status\n", False), (None, True)])
        self.assertEqual(
            [result.name for result in report.results if result.confirm],
            ["display", "mic", "amp"],
        )
        self.assertIn("== slate-s3-pcb", check_pcb.LOG.read_text())

    def test_bad_chip_stops_before_flashing(self):
        report = check_pcb.check(
            "p",
            check_pcb.STEPS,
            check_pcb.Report(),
            run=self.runner([(0, ESPTOOL_GOOD.replace("16MB", "4MB"))]),
            read=lambda *args: self.fail("read after a failed chip check"),
        )
        self.assertFalse(report.ok)
        self.assertEqual(len(self.commands), 1)

    def test_missed_boot_log_asks_for_a_reset_and_reads_again(self):
        reads = [["slate.oled: 1 frames in 2000 ms (33.0 fps)"], good_log()]
        report = check_pcb.check(
            "p",
            ["pcb"],
            check_pcb.Report(),
            run=self.runner([(0, "")]),
            read=lambda *args: reads.pop(0),
        )
        self.assertTrue(report.ok, report.results)
        self.assertEqual(reads, [])

    def test_download_mode_is_named(self):
        report = check_pcb.check(
            "p",
            ["pcb"],
            check_pcb.Report(),
            run=self.runner([(0, "")]),
            read=lambda *args: [
                "rst:0x15 (USB_UART_CHIP_RESET),boot:0x0 (DOWNLOAD(USB/UART0))",
                "waiting for download",
            ],
        )
        self.assertFalse(report.ok)
        self.assertIn("download mode", report.results[-1].detail)

    def test_failed_flash_stops(self):
        report = check_pcb.check(
            "p",
            ["bringup", "pcb"],
            check_pcb.Report(),
            run=self.runner([(2, "")]),
            read=lambda *args: self.fail("read after a failed flash"),
        )
        self.assertEqual(
            [(r.name, r.ok) for r in report.results], [("bringup flash", False)]
        )


if __name__ == "__main__":
    unittest.main()
