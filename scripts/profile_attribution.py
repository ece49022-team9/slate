import argparse
import asyncio
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from slate.board import ROOT
from slate.stack import STT_APP, TTS_APP
from slate.voice.audio import SAMPLE_BYTES, SAMPLE_RATE
from slate.voice.device import simulate

LOG = ROOT / "experiments/progress.jsonl"
RAW = ROOT / ".local/agent-runs/output-latency"
SPEECH_APPS = (TTS_APP, STT_APP)
BOARD_PREBUFFER_MS = 160
COLD_WAIT_SECONDS = 900
COLD_POLL_SECONDS = 15


def speech_containers() -> dict:
    listed = subprocess.run(
        [sys.executable, "-m", "modal", "container", "list", "--json"],
        check=True,
        capture_output=True,
        text=True,
    )
    containers = json.loads(listed.stdout)
    counts = {
        app: sum(1 for container in containers if container["app_name"] == app)
        for app in SPEECH_APPS
    }
    return {"checked_at": datetime.now(UTC).isoformat(), "containers": counts}


def wait_until_cold() -> dict:
    deadline = time.monotonic() + COLD_WAIT_SECONDS
    while True:
        check = speech_containers()
        if not any(check["containers"].values()):
            return check
        if time.monotonic() > deadline:
            raise RuntimeError(f"slate.profile: speech apps stayed warm: {check}")
        print(f"slate.profile: waiting for cold speech apps: {check}", flush=True)
        time.sleep(COLD_POLL_SECONDS)


def span(start: int | None, end: int | None) -> float | None:
    if start is None or end is None:
        return None
    return round((end - start) / 1_000_000)


def board_replay(frames: list[list[int]]) -> dict:
    bytes_per_ms = SAMPLE_RATE * SAMPLE_BYTES / 1000
    playhead = None
    stalls = 0
    stall_ms = 0.0
    for arrived, size in frames:
        if playhead is None:
            playhead = arrived + BOARD_PREBUFFER_MS * 1_000_000
        elif arrived > playhead:
            stalls += 1
            stall_ms += (arrived - playhead) / 1_000_000
            playhead = arrived + BOARD_PREBUFFER_MS * 1_000_000
        playhead += size / bytes_per_ms * 1_000_000
    return {
        "modeled_prebuffer_ms": BOARD_PREBUFFER_MS,
        "modeled_stalls": stalls,
        "modeled_stall_ms": round(stall_ms),
        "reply_audio_ms": round(sum(size for _, size in frames) / bytes_per_ms),
    }


def attribute(timings: dict) -> dict:
    server = timings["server"]["marks_ns"]
    agent = timings.get("agent", {})
    device = timings["device"]["marks_ns"]
    stt = (timings.get("stt") or {}).get("remote", {})
    segments = []
    for segment in timings["tts"]["segments"]:
        remote = segment.get("remote", {})
        client = segment.get("client", {})
        segments.append(
            {
                "audio_ms": round(remote.get("audio_seconds", 0) * 1000),
                "generate_ms": round(remote.get("generate_ms", 0)),
                "remote_first_pcm_ms": round(remote.get("first_pcm_ms", 0)),
                "model_load_ms": round(remote.get("model_load_ms", 0)),
                "model_age_ms": round(remote.get("model_age_ms", 0)),
                "client_spawn_ms": span(client.get("requested"), client.get("spawned")),
                "client_first_pcm_ms": span(
                    client.get("requested"), client.get("first_pcm")
                ),
            }
        )
    return {
        "stt_model_load_ms": stt.get("model_load_ms"),
        "stt_model_age_ms": stt.get("model_age_ms"),
        "end_to_transcript_ms": span(
            server.get("end_requested"), server.get("stt_completed")
        ),
        "agent_ttft_ms": span(agent.get("requested"), agent.get("first_text")),
        "agent_first_to_last_text_ms": span(
            agent.get("first_text"), agent.get("last_text")
        ),
        "agent_last_text_to_completed_ms": span(
            agent.get("last_text"), agent.get("completed")
        ),
        "agent_total_ms": span(
            server.get("agent_requested"), server.get("agent_completed")
        ),
        "agent_completed_to_tts_request_ms": span(
            server.get("agent_completed"), server.get("tts_requested")
        ),
        "tts_request_to_first_pcm_ms": span(
            server.get("tts_requested"), server.get("tts_first_audio")
        ),
        "server_end_to_first_pcm_ms": span(
            server.get("end_requested"), server.get("tts_first_audio")
        ),
        "server_end_to_acknowledgment_pcm_ms": span(
            server.get("end_requested"), server.get("acknowledgment_first_audio")
        ),
        "server_end_to_first_tool_ms": span(
            server.get("end_requested"), server.get("tool_started")
        ),
        "device_end_to_transcript_ms": span(
            device.get("end_requested"), device.get("transcript_received")
        ),
        "device_end_to_reply_text_ms": span(
            device.get("end_requested"), device.get("reply_text_received")
        ),
        "device_end_to_first_audible_ms": span(
            device.get("end_requested"), device.get("reply_first_audible")
        ),
        "device_end_to_reply_final_ms": span(
            device.get("end_requested"), device.get("reply_complete_received")
        ),
        "tts_segments": segments,
        "board_replay": board_replay(timings["device"].get("reply_frames", [])),
    }


async def run(args: argparse.Namespace) -> None:
    check = wait_until_cold() if args.cold else speech_containers()
    print(f"slate.profile: speech apps before the turn: {check}", flush=True)
    started = datetime.now(UTC).isoformat()
    result = await simulate(args.input, profile=True, pause=args.pause)
    if not result.audio:
        raise RuntimeError("slate.profile: the turn returned no reply audio")
    if args.expect and not any(word in result.reply.casefold() for word in args.expect):
        raise RuntimeError(f"slate.profile: reply lacks {args.expect}: {result.reply}")
    metrics = attribute(result.timings)
    entry = {
        "scope": "latency",
        "case": "voice-attribution-turn",
        "status": "passed",
        "at": started,
        "label": args.label,
        "cold_requested": args.cold,
        "pause_after_hello_seconds": args.pause,
        "speech_apps_before": check,
        "git_revision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "harness": "scripts/profile_attribution.py",
        "input": str(args.input),
        "transcript": result.transcript,
        "reply": result.reply,
        "runtime": result.timings.get("agent_runtime"),
        "metrics": metrics,
    }
    RAW.mkdir(parents=True, exist_ok=True)
    (RAW / f"{args.label}.json").write_text(
        json.dumps({**entry, "timings": result.timings}, indent=1)
    )
    with LOG.open("a") as log:
        log.write(json.dumps(entry) + "\n")
    print(json.dumps(entry, indent=1), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--input", type=Path, default=ROOT / ".local/agent-runs/spoken-input.wav"
    )
    parser.add_argument("--label", required=True)
    parser.add_argument("--cold", action="store_true")
    parser.add_argument("--pause", type=float, default=0)
    parser.add_argument(
        "--expect",
        type=lambda text: [word.strip().casefold() for word in text.split(",")],
        default=["12", "twelve"],
    )
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
