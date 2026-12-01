import argparse
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PARTS = ROOT / "hardware/parts.toml"
BOARD = ROOT / "hardware/board.toml"
HEADER = ROOT / "firmware/main/board.h"
PCB = ROOT / "hardware/ESP32_PRELIM_DESIGN.kicad_pcb"
MODULE = "RF_Module:ESP32-S3-WROOM-1"
NET = re.compile(r'\(net "([^"]*)"\)')
FUNCTION = re.compile(r'\(pinfunction "(.+)_\d+"\)')
NAMED_GPIO = {"TXD0": 43, "RXD0": 44, "USB_D-": 19, "USB_D+": 20}
PDM_OVERSAMPLE = 64
RINGING_CM = 10


@dataclass(frozen=True)
class Problem:
    level: str
    device: str
    message: str

    def __str__(self) -> str:
        return f"slate.board: {self.level}: {self.device}: {self.message}"


def load(path: Path = BOARD) -> tuple[dict, dict]:
    return tomllib.loads(path.read_text()), tomllib.loads(PARTS.read_text())


def check(board: dict, parts: dict) -> list[Problem]:
    mcu = parts["mcu"].get(board["mcu"])
    if mcu is None:
        return [Problem("error", "board", f"unknown MCU {board['mcu']}")]
    problems: list[Problem] = []
    used: dict[int, list[tuple[str, str, tuple | None]]] = {}
    for name, device in board["device"].items():

        def report(level: str, message: str, name: str = name) -> None:
            problems.append(Problem(level, name, message))

        part = parts["part"].get(device["part"])
        if part is None:
            report("error", f"unknown part {device['part']}")
            continue
        low, high = part["supply_v"]
        supply = board["supply_v"]
        if not low <= supply <= high:
            report("error", f"needs {low}-{high} V; board supplies {supply} V")
        optional = set(part.get("optional", []))
        if not set(part["pins"]) - optional <= set(device["pins"]) <= set(part["pins"]):
            report("error", f"pins must be {sorted(part['pins'])}")
        for pin, gpio in (device["pins"] | device.get("i2c", {})).items():
            where = f"{pin} on GPIO{gpio}"
            if gpio not in mcu["gpio"]:
                report("error", f"{where}: {mcu['name']} has no GPIO{gpio}")
                continue
            console = (
                name == "console"
                and {"usb_dm": 19, "usb_dp": 20, "uart_tx": 43, "uart_rx": 44}.get(pin)
                == gpio
            )
            if (reason := mcu["reserved"].get(str(gpio))) and not console:
                report("error", f"{where}: reserved for {reason}")
            if part["pins"].get(pin) != "out" and gpio in mcu["input_only"]:
                report("error", f"{where}: input-only pin cannot drive {pin}")
            if reason := mcu["strapping"].get(str(gpio)):
                report("warning", f"{where}: boot pin; {reason}")
            bus = device.get("bus")
            share = (bus, pin) if bus and pin in {"clk", "data", "sda", "scl"} else None
            for owner, owner_pin, owner_share in used.get(gpio, []):
                replaced = board["device"][owner].get("replaces")
                if share and owner_share == share:
                    continue
                if owner == device.get("replaces") or replaced == name:
                    continue
                report("error", f"{where}: already used by {owner}.{owner_pin}")
                break
            used.setdefault(gpio, []).append((name, pin, share))
        if device.get("spi_hz", 0) > part.get("spi_max_hz", float("inf")):
            report(
                "warning",
                f"SPI at {device['spi_hz'] / 1e6:g} MHz is above the datasheet limit "
                f"of {part['spi_max_hz'] / 1e6:g} MHz; confirm on the bench",
            )
        if "rotation" in device and device["rotation"] not in (0, 2):
            report(
                "error",
                f"rotation {device['rotation']} is landscape; "
                "the enclosure is portrait, so use 0 or 2",
            )
        if "sample_hz" in device:
            clock = device["sample_hz"] * PDM_OVERSAMPLE
            low, high = part["clock_hz"]
            if not low <= clock <= high:
                report(
                    "error",
                    f"PDM clock {clock / 1e6:g} MHz is outside the mic's "
                    f"{low / 1e6:g}-{high / 1e6:g} MHz range",
                )
        if device.get("wire_cm", 0) > RINGING_CM:
            report(
                "warning",
                f"{device['wire_cm']} cm wires are longer than {RINGING_CM} cm; "
                "fast clock edges may ring and double-clock the part",
            )
    return problems


def pcb_gpio_nets(path: Path = PCB) -> dict[int, str]:
    text = path.read_text()
    start = text.find(f'\n\t(footprint "{MODULE}"')
    if start < 0:
        return {}
    end = text.index("\n\t)\n", start)
    nets = {}
    for pad in text[start:end].split("\n\t\t(pad ")[1:]:
        net, function = NET.search(pad), FUNCTION.search(pad)
        if not net or not function:
            continue
        name = function.group(1)
        gpio = int(name[2:]) if re.fullmatch(r"IO\d+", name) else NAMED_GPIO.get(name)
        if gpio is not None:
            nets[gpio] = net.group(1)
    return nets


def check_pcb(board: dict, nets: dict[int, str]) -> list[Problem]:
    if not nets:
        return [
            Problem("error", "board", f"the PCB has no {MODULE} footprint to check")
        ]
    problems = []
    assigned: dict[int, str] = {}
    for name, device in board["device"].items():
        for pin, gpio in (device["pins"] | device.get("i2c", {})).items():
            assigned.setdefault(gpio, f"{name}.{pin}")
            net = nets.get(gpio)
            if net is None or net.startswith("unconnected-"):
                problems.append(
                    Problem(
                        "error", name, f"{pin} on GPIO{gpio}: not routed on the PCB"
                    )
                )
    for gpio, net in sorted(nets.items()):
        if gpio not in assigned and not net.startswith("unconnected-"):
            problems.append(
                Problem(
                    "error", "board", f"GPIO{gpio} is routed to {net} but not mapped"
                )
            )
    return problems


def header(board: dict, parts: dict) -> str:
    lines = [
        "#pragma once",
        f'constexpr char BOARD_MCU[] = "{board["mcu"]}";',
    ]
    for name, device in board["device"].items():
        prefix = name.upper()
        pins = device["pins"] | device.get("i2c", {})
        for pin in parts["part"][device["part"]].get("optional", []):
            pins.setdefault(pin, -1)
        for pin, gpio in pins.items():
            lines.append(f"constexpr int {prefix}_{pin.upper()} = {gpio};")
        for key, value in device.items():
            if key.endswith("_hz") or key == "rotation":
                lines.append(f"constexpr unsigned {prefix}_{key.upper()} = {value};")
            elif isinstance(value, bool) and key != "enabled":
                lines.append(
                    f"constexpr bool {prefix}_{key.upper()} = {str(value).lower()};"
                )
    enabled = int(board["device"]["power"].get("enabled", False))
    lines.extend(
        ["#ifndef POWER_ENABLED", f"#define POWER_ENABLED {enabled}", "#endif"]
    )
    return "\n".join(lines) + "\n"


def generated_header() -> str:
    final, parts = load()
    prototype, _ = load(BOARD.with_name("board-prototype.toml"))
    return (
        "#pragma once\n#ifdef SLATE_BOARD_S3\n"
        + header(final, parts)
        + "#else\n"
        + header(prototype, parts)
        + "#endif\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="slate.board")
    parser.add_argument(
        "--check", action="store_true", help="fail if board.h is out of date"
    )
    args = parser.parse_args()
    board, parts = load()
    prototype, _ = load(BOARD.with_name("board-prototype.toml"))
    problems = (
        check(board, parts)
        + check(prototype, parts)
        + check_pcb(board, pcb_gpio_nets())
    )
    for problem in problems:
        print(problem, file=sys.stderr)
    if any(problem.level == "error" for problem in problems):
        sys.exit("slate.board: fix the wiring errors above before building")
    text = generated_header()
    if args.check:
        if HEADER.read_text() != text:
            sys.exit("slate.board: firmware/main/board.h is stale; run make board")
    else:
        HEADER.write_text(text)
    print(f"slate.board: {board['mcu']} wiring ok, {len(problems)} warnings")


if __name__ == "__main__":
    main()
