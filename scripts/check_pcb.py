import argparse
import glob
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

import serial
from slate.board import ROOT, load

BRINGUP_ENV = "slate-s3-bringup"
PCB_ENV = "slate-s3-pcb"
FLASH_BYTES = 16 * 1024 * 1024
PSRAM_BYTES = 8 * 1024 * 1024
BAUD = 921_600
LOG = ROOT / ".local/pcb-check.log"
STEPS = ("chip", "bringup", "pcb")
FPS = re.compile(r"slate\.oled: \d+ frames in \d+ ms \(([\d.]+) fps\)")
LEVEL = re.compile(
    r"(left|right) min=(-?\d+) max=(-?\d+) ac_rms=([\d.]+) (flat|moving)"
)


@dataclass
class Result:
    name: str
    ok: bool
    detail: str


@dataclass
class Report:
    results: list[Result] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str) -> bool:
        self.results.append(Result(name, ok, detail))
        print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}", flush=True)
        return ok

    @property
    def ok(self) -> bool:
        return all(result.ok for result in self.results)


def native_ports() -> list[str]:
    return sorted(glob.glob("/dev/cu.usbmodem*") + glob.glob("/dev/ttyACM*"))


def pick_port(requested: str | None, found: list[str]) -> str:
    if requested:
        return requested
    if len(found) == 1:
        return found[0]
    if not found:
        raise SystemExit(
            "check_pcb: no native USB port found. Plug the USB-C cable into the "
            "PCB, check that the power LED D2 is lit, and pass --port if it shows "
            "another name"
        )
    raise SystemExit(f"check_pcb: several USB ports {found}; pass --port <port>")


def chip(output: str) -> tuple[bool, str]:
    chip_type = re.search(r"Chip type:\s+(.+)", output)
    features = re.search(r"Features:\s+(.+)", output)
    flash = re.search(r"Detected flash size:\s+(\S+)", output)
    if not chip_type:
        return False, "esptool could not talk to the chip; see the esptool output above"
    problems = []
    if "ESP32-S3" not in chip_type.group(1):
        problems.append(f"chip is {chip_type.group(1).strip()}, expected an ESP32-S3")
    if not flash or flash.group(1) != "16MB":
        problems.append(
            f"flash is {flash.group(1) if flash else 'unknown'}, expected 16MB"
        )
    if not features or "Embedded PSRAM 8MB" not in features.group(1):
        problems.append("no embedded 8MB PSRAM in the chip's features")
    size = flash.group(1) if flash else "unknown"
    found = features.group(1).strip() if features else "no features line"
    summary = f"{chip_type.group(1).strip()}, flash {size}, {found}"
    return not problems, "; ".join(problems) or summary


def mcu(lines: Iterable[str]) -> tuple[bool, str]:
    reports = [line for line in lines if line.startswith("slate.mcu: chip=")]
    if not reports:
        return False, "the bring-up image never printed slate.mcu; is it running?"
    fields = dict(re.findall(r"(\w+)=(\S+)", reports[-1]))
    problems = []
    if not fields.get("chip", "").startswith("ESP32-S3"):
        problems.append(f"chip={fields.get('chip')}")
    if fields.get("flash") != str(FLASH_BYTES):
        problems.append(f"flash={fields.get('flash')} bytes, expected {FLASH_BYTES}")
    if fields.get("psram") != str(PSRAM_BYTES):
        problems.append(f"psram={fields.get('psram')} bytes, expected {PSRAM_BYTES}")
    if problems:
        return False, "; ".join(problems)
    return True, (
        f"{fields['chip']} rev {fields.get('rev')}, {fields.get('cores')} cores, "
        "16 MB flash and 8 MB PSRAM initialized, "
        f"{fields.get('free_psram')} bytes PSRAM free"
    )


def expected_lines() -> dict[str, str]:
    board, _ = load()
    tft = board["device"]["tft"]["pins"]
    mic = board["device"]["mic"]
    speaker = board["device"]["speaker"]["pins"]
    return {
        "image": "slate.boot: PCB image",
        "tft": (
            f"slate.boot: TFT on SCK={tft['clk']} MOSI={tft['data']} CS={tft['cs']} "
            f"DC={tft['dc']} RESET={tft['reset']} BACKLIGHT={tft.get('backlight', -1)}"
        ),
        "panel": "slate.display: ST7789 320x240 set up",
        "pdm": (
            f"slate.pdm: I2S0 PDM capture on CLK={mic['pins']['clk']} "
            f"DATA={mic['pins']['data']} at {mic['sample_hz']} Hz"
        ),
        "levels": "slate.mic.check: ",
        "amp": (
            f"slate.speaker: MAX98357A on BCLK={speaker['bclk']} "
            f"LRCLK={speaker['lrclk']} DIN={speaker['din']}"
        ),
        "amp_on": f"SD_MODE GPIO{speaker['sd']} driven high, amp on",
    }


def has(lines: list[str], text: str) -> str | None:
    return next((line for line in lines if text in line), None)


def boot_complete(lines: list[str]) -> bool:
    wanted = expected_lines()
    keys = ("image", "tft", "panel", "pdm", "levels", "amp")
    return all(has(lines, wanted[key]) for key in keys) and any(
        FPS.search(line) for line in lines
    )


def judge_display(lines: list[str], frame_hz: int) -> tuple[bool, str]:
    wanted = expected_lines()
    errors = [line for line in lines if line.startswith("slate.display: ERROR")]
    if errors:
        return False, errors[0]
    if not has(lines, wanted["tft"]):
        return False, f"missing '{wanted['tft']}'; the PCB image did not start the TFT"
    if not has(lines, wanted["panel"]):
        return False, "the TFT driver never reported the ST7789 set up"
    rates = [float(match.group(1)) for line in lines if (match := FPS.search(line))]
    if not rates:
        return False, "no slate.oled frame report; the display task is not drawing"
    if rates[-1] < 0.9 * frame_hz:
        return False, f"drawing at {rates[-1]} fps, below 90% of {frame_hz} fps"
    return True, (
        f"ST7789 set up, drawing at {rates[-1]} fps. The panel cannot answer back: "
        "look at the screen for the orb"
    )


def judge_mic(lines: list[str], slot: str) -> tuple[bool, str]:
    wanted = expected_lines()
    if not has(lines, wanted["pdm"]):
        return (
            False,
            "I2S0 PDM capture did not start; look for slate.pdm errors in the log",
        )
    report = has(lines, wanted["levels"])
    if not report:
        return False, "no slate.mic.check line; the PDM task read no samples"
    levels = {side: state for side, *_, state in LEVEL.findall(report)}
    other = "right" if slot == "left" else "left"
    connector = {"left": "J4", "right": "J3"}
    if levels.get(slot) == "moving" and levels.get(other) == "flat":
        return True, f"mic answers on the {slot} slot ({connector[slot]}): {report}"
    if levels.get(slot) == "moving":
        return True, (
            f"the {slot} slot moves; the {other} slot also moves, which a shared "
            f"PDM data line can show. Speak near the mic to confirm: {report}"
        )
    if levels.get(other) == "moving":
        return False, (
            f"the mic answers on the {other} slot, so it is plugged into "
            f"{connector[other]}; move it to {connector[slot]} or press "
            f"{other[0]} in the monitor: {report}"
        )
    return False, (
        "no mic answered on either slot. Check the mic is seated in "
        f"{connector[slot]}, 3.3 V on its pin 1, and the clock on its pin 4: {report}"
    )


def judge_amp(lines: list[str]) -> tuple[bool, str]:
    wanted = expected_lines()
    failures = [
        line
        for line in lines
        if line.startswith("slate.speaker:") and ("failed" in line or "ERROR" in line)
    ]
    if failures:
        return False, failures[0]
    line = has(lines, wanted["amp"])
    if not line:
        return False, "the MAX98357A I2S output never started"
    if wanted["amp_on"] not in line:
        return False, f"SD_MODE is not driven high, so the amp stays shut down: {line}"
    return True, (
        "I2S running and SD_MODE high. The amp cannot answer back: press t in the "
        "monitor to hear the 440 Hz test tone"
    )


Runner = Callable[[list[str]], tuple[int, str]]
Reader = Callable[[str, float, Callable[[list[str]], bool], bytes | None], list[str]]


def run_command(command: list[str]) -> tuple[int, str]:
    print("$ " + " ".join(command), flush=True)
    process = subprocess.Popen(
        command,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    output = []
    assert process.stdout
    for line in process.stdout:
        print("  " + line.rstrip(), flush=True)
        output.append(line)
    return process.wait(), "".join(output)


def open_port(port: str) -> serial.Serial:
    link = serial.Serial()
    link.port = port
    link.baudrate = BAUD
    link.timeout = 0.2
    link.dtr = False
    link.rts = False
    link.open()
    return link


def read_lines(
    port: str,
    seconds: float,
    done: Callable[[list[str]], bool],
    send: bytes | None = None,
    opener: Callable[[str], serial.Serial] = open_port,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    lines: list[str] = []
    buffer = b""
    deadline = clock() + seconds
    while clock() < deadline:
        try:
            with opener(port) as link:
                sent_at = None
                while clock() < deadline:
                    if send and (sent_at is None or clock() - sent_at >= 2):
                        link.write(send)
                        sent_at = clock()
                    buffer += link.read(4096)
                    *complete, buffer = buffer.split(b"\n")
                    lines += [
                        raw.decode(errors="replace").rstrip("\r") for raw in complete
                    ]
                    if done(lines):
                        return lines
        except (serial.SerialException, OSError):
            sleep(0.2)
    return lines


def save(name: str, lines: list[str]) -> None:
    LOG.parent.mkdir(exist_ok=True)
    with LOG.open("a") as log:
        log.write(f"== {name}\n" + "".join(line + "\n" for line in lines))


def check(
    port: str,
    steps: Iterable[str],
    report: Report,
    run: Runner = run_command,
    read: Reader = read_lines,
    boot_seconds: float = 25,
) -> Report:
    board, _ = load()
    steps = set(steps)
    if "chip" in steps:
        print("== 1. chip, flash and PSRAM through the ROM bootloader", flush=True)
        code, output = run(
            [sys.executable, "-m", "esptool", "--port", port, "flash-id"]
        )
        ok, detail = chip(output)
        if not report.add("chip", ok and code == 0, detail):
            return report
    if "bringup" in steps:
        print(f"== 2. flash {BRINGUP_ENV} and read its MCU report", flush=True)
        code, _ = run(["make", "flash", f"FIRMWARE_ENV={BRINGUP_ENV}", f"PORT={port}"])
        if not report.add("bringup flash", code == 0, f"make flash exited {code}"):
            return report
        lines = read(port, 20, lambda seen: mcu(seen)[0], b"!mcu status\n")
        save(BRINGUP_ENV, lines)
        if not report.add("bringup report", *mcu(lines)):
            return report
    if "pcb" in steps:
        print(f"== 3. flash {PCB_ENV} and check its boot log", flush=True)
        code, _ = run(["make", "flash", f"FIRMWARE_ENV={PCB_ENV}", f"PORT={port}"])
        if not report.add("pcb flash", code == 0, f"make flash exited {code}"):
            return report
        lines = read(port, boot_seconds, boot_complete, None)
        if not has(lines, expected_lines()["image"]):
            print(
                "  The boot log was missed. Press the board's RST button (SW1) now; "
                "waiting for it to boot again",
                flush=True,
            )
            lines += read(port, boot_seconds, boot_complete, None)
        save(PCB_ENV, lines)
        booted = has(lines, expected_lines()["image"])
        report.add(
            "pcb image", bool(booted), booted or "never saw slate.boot: PCB image"
        )
        report.add("display", *judge_display(lines, board["device"]["tft"]["frame_hz"]))
        report.add("mic", *judge_mic(lines, board["device"]["mic"]["slot"]))
        report.add("amp", *judge_amp(lines))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="check_pcb",
        description="First power-up check of the Slate PCB over its native USB port",
    )
    parser.add_argument(
        "--port", help="native USB port, found automatically if only one"
    )
    parser.add_argument(
        "--only", action="append", choices=STEPS, help="run only these steps"
    )
    args = parser.parse_args()
    port = pick_port(args.port, native_ports())
    LOG.parent.mkdir(exist_ok=True)
    LOG.write_text("")
    print(f"check_pcb: using {port}; logs go to {LOG}", flush=True)
    report = check(port, args.only or STEPS, Report())
    print()
    for result in report.results:
        print(f"{'PASS' if result.ok else 'FAIL'}  {result.name}")
    print("check_pcb: all steps passed" if report.ok else "check_pcb: FAILED")
    sys.exit(0 if report.ok else 1)


if __name__ == "__main__":
    main()
