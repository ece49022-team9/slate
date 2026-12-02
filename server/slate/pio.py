import fcntl
import os
import subprocess
import sys
from pathlib import Path

from slate.board import ROOT

FIRMWARE = ROOT / "firmware"
REINSTALL = "*** Reinstall Arduino framework ***"
STOCK = "stock"


def core_folder() -> Path:
    return Path(os.environ.get("PLATFORMIO_CORE_DIR", Path.home() / ".platformio"))


def settings(defaults: Path) -> str:
    if not defaults.exists():
        return STOCK
    first = defaults.read_text().split("\n", 1)[0]
    return first if first.startswith("# TASMOTA__") else STOCK


def run(command: list[str]) -> tuple[int, bool]:
    reinstalled = False
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    ) as process:
        for line in process.stdout:
            sys.stdout.write(line)
            reinstalled = reinstalled or REINSTALL in line
    sys.stdout.flush()
    return process.returncode, reinstalled


def build(
    command: list[str], firmware: Path = FIRMWARE, core: Path | None = None
) -> int:
    core = core or core_folder()
    core.mkdir(parents=True, exist_ok=True)
    defaults = firmware / "sdkconfig.defaults"
    marker = core / "slate-framework-settings"
    with (core / "slate-build.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(
                f"slate.pio: waiting for another firmware build in {core}", flush=True
            )
            fcntl.flock(lock, fcntl.LOCK_EX)
        built_for = marker.read_text().strip() if marker.exists() else "unknown"
        wanted = settings(defaults)
        was, now = (name.removeprefix("# TASMOTA__") for name in (built_for, wanted))
        if wanted != STOCK and wanted != built_for:
            print(
                f"slate.pio: the framework in {core} was last built for {was}, "
                f"not this tree's {now}; rebuilding it",
                flush=True,
            )
            defaults.unlink()
        for attempt in range(2):
            code, reinstalled = run(command)
            if code:
                return code
            marker.write_text(settings(defaults) + "\n")
            if not reinstalled:
                return 0
            if not attempt:
                print(
                    "slate.pio: the framework was rebuilt; building again so this "
                    "image matches every later build",
                    flush=True,
                )
        return 0


def main() -> None:
    command = sys.argv[1:]
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        sys.exit("usage: python -m slate.pio -- <pio command>")
    sys.exit(build(command))


if __name__ == "__main__":
    main()
