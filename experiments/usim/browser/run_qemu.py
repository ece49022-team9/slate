import asyncio
import json
import os
import re
import time
from pathlib import Path

from slate.breadboard import breadboard
from slate.st7789 import png, rgb888
from slate.voice.device import ProtocolDevice, cloud
from slate.voice.firmware import stereo_pcm

AUDIO_DIR = Path("/tmp/usim-browser-scratch/audio")
OUT_DIR = Path("experiments/usim/browser")
SHOT_DIR = OUT_DIR / "screenshots"
RESULTS_PATH = OUT_DIR / "results.json"


async def drain_announcements() -> None:
    url, token = cloud()
    dev = ProtocolDevice(url, token, played=True, approve=False)
    await dev.connect()
    try:
        await asyncio.sleep(10)
    finally:
        await dev.close()


def save_shot(bench, name: str) -> str:
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    model = bench.panel
    view = model.frames[-1].view if model.frames else model.glass()
    path = SHOT_DIR / f"{name}.png"
    path.write_bytes(png(rgb888(view)))
    return str(path)


async def run_qemu_turn(
    bench,
    turn_name: str,
    wav_path: Path,
    *,
    decline_approval: bool = False,
) -> dict:
    start_line = len(bench.link.lines)
    shots: dict[str, str] = {}

    bench.link.type("z")
    await asyncio.sleep(0.5)
    shots["idle"] = save_shot(bench, f"{turn_name}_01_idle")

    bench.link.type("l")
    await bench.link.wait_for("slate.mic.channel:", 15)
    bench.link.type("1")
    await bench.link.wait_for("slate.state: 1", 15)
    await asyncio.sleep(0.4)
    shots["listening"] = save_shot(bench, f"{turn_name}_02_listening")

    stereo = stereo_pcm(wav_path, bench.slot)
    await bench.play(stereo)
    end_t = time.monotonic()
    bench.link.type("3")

    approval_seen = False
    outcome_line = None
    transcript_line = None
    reply_line = None
    audio_line = None
    tool_lines: list[str] = []
    approval_lines: list[str] = []
    seen_thinking_shot = False
    seen_speaking_shot = False
    deadline = time.monotonic() + 180

    cursor = start_line
    while time.monotonic() < deadline:
        await asyncio.sleep(0.15)
        lines = bench.link.lines
        while cursor < len(lines):
            line = lines[cursor]
            cursor += 1
            if "slate.transcript:" in line:
                transcript_line = line
            elif "slate.cloud.tool:" in line:
                tool_lines.append(line)
                if not seen_thinking_shot:
                    await asyncio.sleep(0.4)
                    shots["thinking_tool"] = save_shot(
                        bench, f"{turn_name}_03_thinking_tool"
                    )
                    seen_thinking_shot = True
            elif "slate.approval:" in line:
                approval_lines.append(line)
                if (
                    decline_approval
                    and not approval_seen
                    and "opened" in line
                    or (decline_approval and not approval_seen and "pending" in line)
                    or (
                        decline_approval
                        and not approval_seen
                        and "answered" not in line
                        and "cleared" not in line
                        and "closed" not in line
                    )
                ):
                    approval_seen = True
                    await asyncio.sleep(1.5)
                    shots["approval_card"] = save_shot(
                        bench, f"{turn_name}_04_approval_card"
                    )
                    bench.link.type("n")
            elif "slate.state: 3" in line and not seen_thinking_shot:
                await asyncio.sleep(0.4)
                shots["thinking"] = save_shot(bench, f"{turn_name}_03_thinking")
            elif "slate.state: 4" in line and not seen_speaking_shot:
                seen_speaking_shot = True
                await asyncio.sleep(0.6)
                shots["speaking"] = save_shot(bench, f"{turn_name}_05_speaking")
            elif "slate.outcome:" in line:
                outcome_line = line
            elif "slate.reply:" in line:
                reply_line = line
            elif "slate.reply.audio:" in line:
                audio_line = line
        if reply_line and audio_line:
            await asyncio.sleep(2.5)
            while cursor < len(bench.link.lines):
                line = bench.link.lines[cursor]
                cursor += 1
                if "slate.outcome:" in line:
                    outcome_line = line
                elif "slate.approval:" in line:
                    approval_lines.append(line)
            break

    shots["final_outcome"] = save_shot(bench, f"{turn_name}_06_final_outcome")
    total_s = round(time.monotonic() - end_t, 2)
    relevant_logs = [
        line
        for line in bench.link.lines[start_line:]
        if any(
            prefix in line
            for prefix in (
                "slate.state:",
                "slate.transcript:",
                "slate.cloud.tool:",
                "slate.approval:",
                "slate.outcome:",
                "slate.reply",
                "slate.display:",
                "slate.cloud:",
            )
        )
    ]

    transcript = (
        transcript_line.split("slate.transcript:", 1)[1].strip()
        if transcript_line
        else ""
    )
    reply = reply_line.split("slate.reply:", 1)[1].strip() if reply_line else ""
    audio_bytes = 0
    if audio_line:
        m = re.search(r"(\d+) bytes", audio_line)
        if m:
            audio_bytes = int(m.group(1))
    outcome = outcome_line.split("slate.outcome:", 1)[1].strip() if outcome_line else ""

    return {
        "id": turn_name,
        "wav": str(wav_path),
        "total_s": total_s,
        "transcript": transcript,
        "reply": reply,
        "audio_bytes": audio_bytes,
        "outcome_log": outcome,
        "tool_logs": tool_lines,
        "approval_logs": approval_lines,
        "screenshots": shots,
        "firmware_logs": relevant_logs,
        "panel_issues": dict(bench.panel.issue_counts),
    }


async def main() -> None:
    os.environ["SLATE_APP"] = "slate-usim-browser"
    print("Draining any pending announcements...", flush=True)
    await drain_announcements()

    turns = [
        ("qemu_s01_pmu_hours", AUDIO_DIR / "s01_pmu_hours.wav", False),
        ("qemu_s05_httpbin_decline", AUDIO_DIR / "s05_httpbin_form.wav", True),
        ("qemu_s09b_dead_domain", AUDIO_DIR / "s09b_dead_domain_speakable.wav", False),
    ]
    results = []
    async with breadboard(panel="tft", realtime=True) as bench:
        print("Waiting for QEMU TFT to connect to slate-usim-browser...", flush=True)
        await bench.link.wait_for("slate.cloud: connected", 120)
        await asyncio.sleep(2.0)
        for name, wav, decline in turns:
            print(f"\n=== QEMU TFT Turn: {name} ===", flush=True)
            res = await run_qemu_turn(bench, name, wav, decline_approval=decline)
            results.append(res)
            print(
                f"  transcript: {res['transcript']!r}\n"
                f"  outcome_log: {res['outcome_log']!r}\n"
                f"  tool_logs: {res['tool_logs']}\n"
                f"  approval_logs: {res['approval_logs']}\n"
                f"  reply: {res['reply'][:220]!r}\n"
                f"  audio_bytes: {res['audio_bytes']} | total_s: {res['total_s']}\n"
                f"  screenshots: {res['screenshots']}",
                flush=True,
            )

    data = json.loads(RESULTS_PATH.read_text()) if RESULTS_PATH.exists() else {}
    data["qemu_turns"] = results
    RESULTS_PATH.write_text(json.dumps(data, indent=2) + "\n")
    print("\nSaved QEMU TFT results to", RESULTS_PATH, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
