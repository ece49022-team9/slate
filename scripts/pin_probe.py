import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from slate.board import ROOT, load

OPENOCD = Path.home() / ".platformio/packages/tool-openocd-esp32"
IO_MUX = 0x60009004
OUT_SEL = 0x60004554
OUT = (0x60004004, 0x60004010)
ENABLE = (0x60004020, 0x6000402C)
IN = (0x6000403C, 0x60004040)
FUN_WPD = 1 << 7
FUN_WPU = 1 << 8
FUN_IE = 1 << 9
SIMPLE_OUT = 256
SKIP = {19, 20, *range(26, 38)}
LINE = re.compile(r"^PIN (\d+) (0x[0-9a-f]+|\d+)" + r" (\d+)" * 6 + "$")
SHORT = "a short, a solder bridge or a heavy load"
NO_PINS = "openocd read no pins: is the board on native USB with its debugger free?"


def pins(board: dict) -> dict[int, str]:
    found: dict[int, str] = {}
    for name, device in board["device"].items():
        if name == "oled":
            continue
        for pin, gpio in (device["pins"] | device.get("i2c", {})).items():
            if gpio >= 0 and gpio not in SKIP:
                found.setdefault(gpio, f"{name}.{pin}")
    return dict(sorted(found.items()))


def bank(gpio: int) -> tuple[int, int]:
    return (0, gpio) if gpio < 32 else (1, gpio - 32)


def script(gpios: list[int]) -> str:
    lines = [
        "init",
        "halt",
        "proc rd {a} { return [lindex [read_memory $a 32 1] 0] }",
        "proc wr {a v} { write_memory $a 32 [list $v] }",
    ]
    for gpio in gpios:
        b, bit = bank(gpio)
        mux = IO_MUX + 4 * gpio
        lines += [
            f"set mux [rd {mux:#x}]",
            f"set sel [expr {{[rd {OUT_SEL + 4 * gpio:#x}] & 0x1ff}}]",
            f"set en [expr {{([rd {ENABLE[b]:#x}] >> {bit}) & 1}}]",
            f"set out [expr {{([rd {OUT[b]:#x}] >> {bit}) & 1}}]",
            f"wr {mux:#x} [expr {{$mux | {FUN_IE}}}]",
            f"set now [expr {{([rd {IN[b]:#x}] >> {bit}) & 1}}]",
            "set up $now",
            "set down $now",
            "if {!$en} {",
            f"  wr {mux:#x} [expr {{($mux | {FUN_IE} | {FUN_WPU}) & ~{FUN_WPD}}}]",
            f"  set up [expr {{([rd {IN[b]:#x}] >> {bit}) & 1}}]",
            f"  wr {mux:#x} [expr {{($mux | {FUN_IE} | {FUN_WPD}) & ~{FUN_WPU}}}]",
            f"  set down [expr {{([rd {IN[b]:#x}] >> {bit}) & 1}}]",
            "}",
            f"wr {mux:#x} $mux",
            f'echo "PIN {gpio} $mux $sel $en $out $now $up $down"',
        ]
    lines += ["resume", "shutdown"]
    return "\n".join(lines) + "\n"


def judge(
    name: str, mux: int, sel: int, en: int, out: int, now: int, up: int, down: int
) -> tuple[str, str]:
    pulls = ("pull-up " if mux & FUN_WPU else "") + (
        "pull-down" if mux & FUN_WPD else ""
    )
    if en:
        mode = "gpio out" if sel == SIMPLE_OUT else f"peripheral signal {sel}"
        if sel == SIMPLE_OUT and out != now:
            want = "high" if out else "low"
            got = "high" if now else "low"
            return (
                f"{mode}, set {want}, reads {got}",
                f"FAULT: driven {want} but the pad reads {got}: {SHORT}",
            )
        return f"{mode}, reads {'high' if now else 'low'}", "ok"
    state = f"input {pulls.strip() or 'no pulls'}, reads {'high' if now else 'low'}"
    if up == 1 and down == 0:
        return state, "floating, nothing outside drives it"
    if up == down:
        return state, f"held {'high' if up else 'low'} from outside the chip"
    return state, f"odd: pull-up reads {up}, pull-down reads {down}"


def probe(names: dict[int, str]) -> list[tuple[int, str, str, str]]:
    with tempfile.NamedTemporaryFile("w", suffix=".cfg", delete=False) as handle:
        handle.write(script(list(names)))
    command = [
        str(OPENOCD / "bin/openocd"),
        "-s",
        str(OPENOCD / "share/openocd/scripts"),
        "-f",
        "board/esp32s3-builtin.cfg",
        "-f",
        handle.name,
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    rows = []
    for line in (result.stdout + result.stderr).splitlines():
        if match := LINE.match(line.strip()):
            gpio, *values = (int(value, 0) for value in match.groups())
            state, verdict = judge(names[gpio], *values)
            rows.append((gpio, names[gpio], state, verdict))
    if not rows:
        sys.exit(f"pin_probe: {NO_PINS}\n{result.stderr[-2000:]}")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(prog="pin_probe")
    parser.add_argument("--board", default="board.toml", help="board map in hardware/")
    args = parser.parse_args()
    board, _ = load(ROOT / "hardware" / args.board)
    rows = probe(pins(board))
    width = max(len(name) for _, name, _, _ in rows)
    for gpio, name, state, verdict in rows:
        print(f"GPIO{gpio:<3} {name:<{width}}  {state:<44} {verdict}")
    if any(verdict.startswith("FAULT") for *_, verdict in rows):
        sys.exit(1)


if __name__ == "__main__":
    main()
