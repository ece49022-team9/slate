import argparse
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import serial
from slate.wake_replay import (
    ReplayHost,
    evaluate_model_on_trace,
    load_trace_file,
    parse_trace_lines,
    read_wav_int16,
    save_trace_jsonl,
    summarize_pcm_and_features,
    verify_trace,
)

BAUD = 921600
ROOT = Path(__file__).resolve().parents[1]


class TraceSerial:
    def __init__(self, port: str) -> None:
        self.link = serial.Serial()
        self.link.port = port
        self.link.baudrate = BAUD
        self.link.timeout = 0.05
        self.link.dtr = False
        self.link.rts = False
        self.link.open()
        self.lines: list[tuple[float, str]] = []
        self.lock = threading.Lock()
        self.running = True
        self.thread = threading.Thread(target=self._read_loop, daemon=True)
        self.thread.start()

    def _read_loop(self) -> None:
        buf = bytearray()
        while self.running:
            chunk = self.link.read(16384)
            if not chunk:
                continue
            now = time.monotonic()
            buf += chunk
            while True:
                nl = buf.find(b"\n")
                if nl < 0:
                    break
                raw = bytes(buf[:nl])
                del buf[: nl + 1]
                line = raw.decode(errors="replace").rstrip("\r")
                with self.lock:
                    self.lines.append((now, line))
                if (
                    "slate.wake:" in line
                    or "slate.wake.perf:" in line
                    or "slate.wake.trace.begin:" in line
                    or "slate.wake.trace.end:" in line
                ):
                    print(f"  board: {line}", flush=True)

    def send(self, text: str) -> None:
        self.link.write(text.encode())

    def since(self, start: float) -> list[tuple[float, str]]:
        with self.lock:
            return [(t, line) for t, line in self.lines if t >= start]

    def wait_for(self, pattern: str, start: float, seconds: float = 3.0) -> str | None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for _, line in self.since(start):
                if pattern in line:
                    return line
            time.sleep(0.03)
        return None

    def set_toggle(self, key: str, on_text: str, off_text: str, want: bool) -> None:
        for _ in range(3):
            start = time.monotonic()
            self.send(key)
            line = self.wait_for("slate.wake:", start, 2.0)
            if line is None:
                msg = (
                    f"slate.wake.replay: no response to {key!r}, "
                    "flash updated firmware first"
                )
                raise SystemExit(msg)
            if (on_text in line) == want:
                return
            if off_text not in line and on_text not in line:
                continue
        raise SystemExit(f"slate.wake.replay: could not set {key!r} to {want}")

    def close(self) -> None:
        self.running = False
        self.thread.join(timeout=1.0)
        self.link.close()


def play_clip(path: Path) -> tuple[float, float]:
    started = time.monotonic()
    subprocess.run(["afplay", str(path)], check=True)
    return started, time.monotonic()


def analyze_channel_gap(
    host: ReplayHost, model_path: Path, session, clips_root: Path
) -> dict:
    if not session.epochs or not session.trials:
        return {}
    ep = session.epochs[-1]
    if not ep.hops:
        return {}
    board_comparisons = []
    for trial in session.trials:
        wav_rel = trial.get("file")
        if not wav_rel:
            continue
        wav_path = clips_root / wav_rel
        if not wav_path.exists():
            continue
        t0 = float(trial["started"])
        t1 = float(trial["ended"]) + 0.6
        win_hops = [h for h in ep.hops if t0 <= h.timestamp <= t1 and h.valid]
        if not win_hops:
            continue
        board_feat = np.array([h.features for h in win_hops], dtype=np.int8)
        board_pcm = (
            np.array([s for h in win_hops for s in (h.pcm or [])], dtype=np.int16)
            if all(h.pcm is not None for h in win_hops)
            else np.zeros(0, dtype=np.int16)
        )
        clean_pcm = read_wav_int16(wav_path)
        host.reset()
        clean_hops = [
            (True, clean_pcm[i : i + 160].tolist())
            for i in range(0, len(clean_pcm) - 160 + 1, 160)
        ]
        clean_rep = host.replay_pcm(clean_hops)
        clean_feat = np.array(
            [r[6] for r in clean_rep if r[0] and r[6] is not None], dtype=np.int8
        )
        clean_max_prob = max((r[3] for r in clean_rep), default=0)
        board_max_prob = max((h.prob for h in win_hops), default=0)
        board_comparisons.append(
            {
                "file": wav_rel,
                "kind": trial["kind"],
                "text": trial["text"],
                "voice": trial["voice"],
                "clean_max_prob": clean_max_prob,
                "board_max_prob": board_max_prob,
                "clean_stats": summarize_pcm_and_features(clean_pcm, clean_feat),
                "board_stats": summarize_pcm_and_features(board_pcm, board_feat),
            }
        )
    return {"clips": board_comparisons}


def run_capture(args) -> dict:
    manifest_path = Path(args.clips)
    if not manifest_path.exists():
        raise SystemExit(
            f"slate.wake.replay: clips manifest not found at {manifest_path}"
        )
    manifest = json.loads(manifest_path.read_text())
    clips_root = manifest_path.parent
    wakes = manifest["wake"][: args.limit_wake]
    decoys = manifest["decoys"][: args.limit_decoy]
    selected = [*wakes, *decoys]

    board = TraceSerial(args.port)
    trace_key = "F" if args.pcm else "f"
    on_label = "trace features+pcm" if args.pcm else "trace features"
    try:
        time.sleep(0.8)
        board.send("x0")
        time.sleep(0.3)
        board.set_toggle("w", "slate.wake: on", "slate.wake: off", True)
        board.set_toggle("q", "test mode on", "test mode off", True)
        trace_start = time.monotonic()
        board.set_toggle(trace_key, on_label, "trace off", True)
        if board.wait_for("slate.wake.trace.begin:", trace_start, 3.0) is None:
            raise SystemExit(
                "slate.wake.replay: did not receive trace.begin from board"
            )

        print(
            f"slate.wake.replay: 2.0 s quiet baseline + {len(selected)} clips",
            flush=True,
        )
        time.sleep(2.0)
        trials = []
        for idx, entry in enumerate(selected):
            wav_path = clips_root / entry["file"]
            started, ended = play_clip(wav_path)
            time.sleep(args.settle)
            trials.append(
                {
                    "kind": entry["kind"],
                    "text": entry["text"],
                    "voice": entry["voice"],
                    "variant": entry.get("variant", "plain"),
                    "file": entry["file"],
                    "started": started,
                    "ended": ended,
                }
            )
            label = f"{entry['kind']} {entry['text']!r} {entry['voice']}"
            print(f"  {idx + 1}/{len(selected)} {label}", flush=True)
            time.sleep(0.4)

        stop_at = time.monotonic()
        board.set_toggle(trace_key, on_label, "trace off", False)
        board.wait_for("slate.wake.trace.end:", stop_at, 3.0)
        board.set_toggle("q", "test mode on", "test mode off", False)
        board.send("0")
        raw_lines = board.since(trace_start)
    finally:
        board.close()

    save_trace_jsonl(args.output, raw_lines, trials)
    session = parse_trace_lines(raw_lines)
    session.trials = trials
    with ReplayHost() as host:
        verification = verify_trace(session, args.model, host=host)
        eval_report = evaluate_model_on_trace(
            session, args.model, settle_s=args.settle, host=host
        )
        channel_gap = analyze_channel_gap(host, args.model, session, clips_root)

    summary = {
        "trace_file": str(args.output),
        "verification": verification,
        "board_eval": {k: v for k, v in eval_report.items() if k != "trials"},
        "trials": eval_report["trials"],
        "channel_gap": channel_gap,
    }
    summary_path = args.output.with_suffix(".summary.json")
    summary_path.write_text(json.dumps(summary, indent=1) + "\n")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Capture wake features over USB and verify bit-exact replay."
    )
    parser.add_argument("--capture", action="store_true")
    parser.add_argument("--verify", type=Path)
    parser.add_argument("--eval", type=Path)
    parser.add_argument("--port", default="/dev/cu.usbmodem101")
    parser.add_argument(
        "--model", type=Path, default=ROOT / "firmware/wake/hey_slate.tflite"
    )
    parser.add_argument(
        "--clips", type=Path, default=ROOT / "tests/wake_clips/manifest.json"
    )
    parser.add_argument("--limit-wake", type=int, default=8)
    parser.add_argument("--limit-decoy", type=int, default=8)
    parser.add_argument("--pcm", action="store_true", default=True)
    parser.add_argument("--no-pcm", dest="pcm", action="store_false")
    parser.add_argument("--settle", type=float, default=1.2)
    parser.add_argument("--cutoff", type=int)
    parser.add_argument("--window", type=int)
    parser.add_argument(
        "--output", type=Path, default=Path(".local/sprint3/wake-feature-trace.jsonl")
    )
    args = parser.parse_args()

    if args.capture:
        summary = run_capture(args)
        print(
            json.dumps(
                {
                    "trace_file": summary["trace_file"],
                    "verification": summary["verification"],
                    "board_eval": summary["board_eval"],
                },
                indent=1,
            )
        )
        sys.exit(0 if summary["verification"]["bit_exact"] else 1)

    if args.verify:
        session = load_trace_file(args.verify)
        result = verify_trace(session, args.model)
        print(json.dumps(result, indent=1))
        sys.exit(0 if result["bit_exact"] else 1)

    if args.eval:
        session = load_trace_file(args.eval)
        result = evaluate_model_on_trace(
            session,
            args.model,
            cutoff=args.cutoff,
            window=args.window,
            settle_s=args.settle,
        )
        print(
            json.dumps(
                {k: v for k, v in result.items() if k != "trials"},
                indent=1,
            )
        )
        return

    parser.error("pass --capture, --verify <trace>, or --eval <trace>")


if __name__ == "__main__":
    main()
