import argparse
import asyncio
import json
import os
import random
import statistics
import time
import wave
from dataclasses import asdict
from pathlib import Path

import modal
import numpy as np
import soxr
from slate.stack import STT_APP
from slate.turns import Event, Machine, State
from slate.voice.audio import SAMPLE_RATE
from slate.voice.client import Pause, moshi_stream
from slate.voice.endpoint import Endpoint, EndpointSettings, dangling, words
from slate.wake import EndpointAction, Endpointer, level_db

FRAME = SAMPLE_RATE // 50
HOP = SAMPLE_RATE // 100
LEAD_S = 0.5
TAIL_S = 2.0
GAPS_MS = (700, 1200)
SPEECH_GAIN_DB = -16.0
TRIM_BELOW_PEAK_DB = 35.0
DEVICE_LATENCY_S = 0.06
FLUSHES = (1.0, 0.25, 0.0)
SWEEP = [
    EndpointSettings(head=head, done_at=done_at, resume_below=0.3, done_steps=steps)
    for head in (1, 2, 3)
    for done_at in (0.5, 0.6, 0.7, 0.8)
    for steps in (1, 2)
]


def read(path: Path) -> np.ndarray:
    with wave.open(str(path)) as clip:
        rate = clip.getframerate()
        samples = np.frombuffer(clip.readframes(clip.getnframes()), dtype="<i2")
    if clip.getnchannels() != 1:
        raise ValueError(f"slate.eot: {path} must be mono")
    if rate != SAMPLE_RATE:
        samples = soxr.resample(samples, rate, SAMPLE_RATE)
    return samples.astype(np.float64)


def hop_levels(samples: np.ndarray, size: int) -> list[float]:
    return [
        level_db(samples[i : i + size]) for i in range(0, len(samples) - size + 1, size)
    ]


def trim(samples: np.ndarray) -> np.ndarray:
    levels = hop_levels(samples, HOP)
    loud = [
        i for i, level in enumerate(levels) if level >= max(levels) - TRIM_BELOW_PEAK_DB
    ]
    return samples[loud[0] * HOP : (loud[-1] + 1) * HOP]


def noise_bed(noise: np.ndarray, size: int, rng: random.Random) -> np.ndarray:
    parts, total = [], 0
    while total < size:
        start = rng.randrange(0, len(noise) // 2)
        parts.append(noise[start:])
        total += len(noise) - start
    return np.concatenate(parts)[:size]


def clips(folder: Path, noise: np.ndarray) -> list[dict]:
    rng = random.Random(11)
    gain = 10 ** (SPEECH_GAIN_DB / 20)
    made = []
    for line in (folder / "clips.tsv").read_text().splitlines():
        name, kind, voice, first, *rest = line.split("\t")
        second = rest[0] if rest and rest[0] else None
        a = trim(read(folder / f"{name}-a.wav")) * gain
        variants = [(None, a, None)]
        if second:
            b = trim(read(folder / f"{name}-b.wav")) * gain
            variants = [(gap, a, b) for gap in GAPS_MS]
        for gap, a_part, b_part in variants:
            lead = np.zeros(int(LEAD_S * SAMPLE_RATE))
            pieces = [lead, a_part]
            a_end = (len(lead) + len(a_part)) / SAMPLE_RATE
            b_start = None
            if b_part is not None:
                pieces += [np.zeros(int(gap * SAMPLE_RATE / 1000)), b_part]
                b_start = a_end + gap / 1000
            speech = np.concatenate(pieces)
            end = len(speech) / SAMPLE_RATE
            signal = np.concatenate([speech, np.zeros(int(TAIL_S * SAMPLE_RATE))])
            signal = signal + noise_bed(noise, len(signal), rng)
            made.append(
                {
                    "id": name if gap is None else f"{name}-{gap}",
                    "kind": kind,
                    "voice": voice,
                    "text": first if not second else f"{first} {second}",
                    "gap_ms": gap,
                    "speech_start": LEAD_S,
                    "a_end": a_end,
                    "b_start": b_start,
                    "speech_end": end,
                    "pcm": np.clip(signal, -32768, 32767).astype("<i2"),
                }
            )
    return made


async def stream(pcm: np.ndarray, cut: float | None, flush: float | None) -> dict:
    data = pcm.tobytes()
    stop = len(data) if cut is None else min(len(data), int(cut * SAMPLE_RATE) * 2)
    stop -= stop % (FRAME * 2)
    begin = time.monotonic()
    ended = None

    async def audio():
        nonlocal ended
        for index, offset in enumerate(range(0, stop, FRAME * 2)):
            await asyncio.sleep(max(0, begin + (index + 1) / 50 - time.monotonic()))
            yield data[offset : offset + FRAME * 2]
        ended = time.monotonic() - begin

    items = []
    last_text = None
    async for piece in moshi_stream(audio(), pauses=True, flush_seconds=flush):
        now = time.monotonic() - begin
        if isinstance(piece, Pause):
            items.append(["pause", round(now, 4), piece.step, list(piece.heads)])
        else:
            items.append(["text", round(now, 4), piece])
            last_text = now
    completed = time.monotonic() - begin
    return {
        "items": items,
        "sent_s": stop / 2 / SAMPLE_RATE,
        "ended": ended,
        "completed": completed,
        "last_text": last_text,
        "finalize_ms": round((completed - ended) * 1000),
        "text": "".join(item[2] for item in items if item[0] == "text").strip(),
    }


class HeadOnly(Endpoint):
    def wanted(self) -> str:
        if self.state == "done":
            return "pending" if self.chance < self.settings.resume_below else "done"
        return "done" if self.above >= self.settings.done_steps else "pending"


class PendingOnlyWhenDangling(Endpoint):
    def wanted(self) -> str | None:
        if dangling(self.text):
            return "pending"
        if self.above >= self.settings.done_steps:
            return "done"
        return self.state if self.state == "done" else None

    def decide(self) -> str | None:
        if self.chance is None or not words(self.text):
            return None
        wanted = self.wanted()
        if wanted is None or wanted == self.state:
            return None
        self.state = wanted
        return wanted


POLICIES = {
    "transcript_and_heads": Endpoint,
    "heads_only": HeadOnly,
    "pending_only_when_dangling": PendingOnlyWhenDangling,
}


def hints(
    items: list, settings: EndpointSettings, policy: str = "transcript_and_heads"
) -> list[tuple[float, str]]:
    endpoint = POLICIES[policy](settings)
    changes = []
    for item in items:
        if item[0] == "pause":
            state = endpoint.paused(Pause(item[2], tuple(item[3])))
        else:
            state = endpoint.heard(item[2])
        if state is not None:
            changes.append((item[1], state))
    return changes


def floor_of(pcm: np.ndarray) -> float:
    return float(np.median(hop_levels(pcm[: int(LEAD_S * SAMPLE_RATE)], HOP)))


def device_end(
    pcm: np.ndarray, changes: list[tuple[float, str]] | None, base_ms: int | None = None
) -> float | None:
    machine = Machine()
    machine.seed_floor(floor_of(pcm))
    machine.event(Event.WAKE, 0)
    pending = list(changes or [])
    for index, level in enumerate(hop_levels(pcm.astype(np.float64), FRAME)):
        seconds = (index + 1) / 50
        now = (index + 1) * 20
        while pending and pending[0][0] + DEVICE_LATENCY_S <= seconds:
            _, state = pending.pop(0)
            machine.event(
                Event.HINT_DONE if state == "done" else Event.HINT_PENDING, now
            )
        machine.audio(level, now)
        machine.tick(now)
        if machine.state == State.THINKING:
            return seconds
        if machine.state != State.LISTENING:
            return None
    return None


def firmware_end(pcm: np.ndarray) -> float | None:
    endpointer = Endpointer()
    endpointer.start(floor_of(pcm))
    for index, level in enumerate(hop_levels(pcm.astype(np.float64), HOP)):
        action = endpointer.step(level)
        if action is EndpointAction.FINISH:
            return (index + 1) / 100
        if action is EndpointAction.ABANDON:
            return None
    return None


def crossing(items: list, head: int, threshold: float, after: float) -> float | None:
    found = None
    below = True
    for item in items:
        if item[0] != "pause" or item[1] < after or item[2] < 12:
            continue
        if item[3][head] >= threshold:
            if below:
                found = item[1]
            below = False
        else:
            below = True
            found = None
    return found


def peak(items: list, head: int, start: float, end: float) -> float | None:
    values = [
        item[3][head]
        for item in items
        if item[0] == "pause" and start <= item[1] <= end
    ]
    return max(values) if values else None


async def warm() -> None:
    started = time.monotonic()
    await modal.Cls.from_name(STT_APP, "SpeechToText")().warm.remote.aio()
    print(f"slate.eot: {STT_APP} warm after {time.monotonic() - started:.1f} s")


def same_words(a: str, b: str) -> bool:
    return words(a) == words(b)


async def observe(args: argparse.Namespace) -> None:
    noise = read(args.noise)
    made = clips(args.clips, noise)
    print(f"slate.eot: {len(made)} clips through {STT_APP}", flush=True)
    await warm()
    results = []
    for clip in made:
        run = await stream(clip["pcm"], None, None)
        meta = {k: v for k, v in clip.items() if k != "pcm"}
        print(
            f"{clip['id']}: {run['text']!r} finalize {run['finalize_ms']} ms",
            flush=True,
        )
        results.append({**meta, "observe": run})
    args.out.write_text(json.dumps(results, indent=1))


def evaluate(
    clip: dict,
    pcm: np.ndarray,
    settings: EndpointSettings,
    policy: str = "transcript_and_heads",
) -> dict:
    items = clip["observe"]["items"]
    changes = hints(items, settings, policy)
    end = clip["speech_end"]
    after = device_end(pcm, changes)
    cut = after is not None and after < end
    done_after = [t for t, state in changes if state == "done" and t >= end - 1.0]
    false_done = [
        t
        for t, state in changes
        if state == "done" and clip["speech_start"] + 0.3 <= t < end - 0.3
    ]
    return {
        "changes": changes,
        "device_end": after,
        "cut_early": cut,
        "done_ms": round((done_after[0] - end) * 1000) if done_after else None,
        "false_done": len(false_done),
    }


def sweep(results: list, pcms: dict) -> list[dict]:
    rows = []
    for policy in POLICIES:
        for settings in SWEEP:
            rows.append(sweep_row(results, pcms, settings, policy))
    return rows


def sweep_row(
    results: list, pcms: dict, settings: EndpointSettings, policy: str
) -> dict:
    latencies, cuts, falses, never = [], 0, 0, 0
    for clip in results:
        got = evaluate(clip, pcms[clip["id"]], settings, policy)
        cuts += got["cut_early"]
        falses += got["false_done"] > 0
        if got["device_end"] is None:
            never += 1
        elif not got["cut_early"]:
            latencies.append(got["device_end"] - clip["speech_end"])
    return {
        "policy": policy,
        "settings": asdict(settings),
        "median_ms": round(statistics.median(latencies) * 1000),
        "p90_ms": round(float(np.percentile(latencies, 90)) * 1000),
        "max_ms": round(max(latencies) * 1000),
        "cut_early": cuts,
        "clips_with_false_done": falses,
        "never_ended": never,
    }


def chosen() -> EndpointSettings:
    return EndpointSettings()


async def finalize(args: argparse.Namespace) -> None:
    results = json.loads(args.out.read_text())
    noise = read(args.noise)
    pcms = {clip["id"]: clip["pcm"] for clip in clips(args.clips, noise)}
    settings = chosen()
    await warm()
    for clip in results:
        pcm = pcms[clip["id"]]
        got = evaluate(clip, pcm, settings)
        cut = got["device_end"] or clip["speech_end"] + TAIL_S
        clip["finalize"] = {}
        for flush in FLUSHES:
            run = await stream(pcm, cut, flush)
            run.pop("items")
            clip["finalize"][str(flush)] = run
            print(
                f"{clip['id']} flush {flush}: {run['finalize_ms']} ms {run['text']!r}",
                flush=True,
            )
    args.out.write_text(json.dumps(results, indent=1))


def ms(value: float | None) -> str:
    return "-" if value is None else f"{round(value * 1000)}"


def report(args: argparse.Namespace) -> None:
    results = json.loads(args.out.read_text())
    noise = read(args.noise)
    pcms = {clip["id"]: clip["pcm"] for clip in clips(args.clips, noise)}
    settings = chosen()
    lines = [
        "| clip | kind | voice | gap ms | transcript | h0>=.6 | h1>=.6 | h2>=.6 | "
        "h3>=.6 | h2 peak in gap | done hint | false done | firmware today | "
        "machine, no hint | machine + hints | finalize 1.0 s | 0.25 s | 0 s |",
        "|" + "---|" * 18,
    ]
    summary = {"firmware": [], "plain": [], "hinted": [], "cuts": {}}
    for name in ("firmware", "plain", "hinted"):
        summary["cuts"][name] = 0
    flushes = {str(flush): [] for flush in FLUSHES}
    mismatched = {str(flush): [] for flush in FLUSHES}
    for clip in results:
        pcm = pcms[clip["id"]]
        items = clip["observe"]["items"]
        end = clip["speech_end"]
        got = evaluate(clip, pcm, settings)
        cross = [crossing(items, head, 0.6, end - 1.0) for head in range(4)]
        gap_peak = None
        if clip["b_start"] is not None:
            gap_peak = peak(items, 2, clip["a_end"], clip["b_start"])
        ends = {
            "firmware": firmware_end(pcm),
            "plain": device_end(pcm, None),
            "hinted": got["device_end"],
        }
        cells = {}
        for name, value in ends.items():
            if value is None:
                cells[name] = "never"
            elif value < end:
                summary["cuts"][name] += 1
                cells[name] = f"cut at {value:.2f} s"
            else:
                summary[name].append(value - end)
                cells[name] = ms(value - end)
        fin = clip.get("finalize", {})
        for flush in flushes:
            if flush in fin:
                flushes[flush].append(fin[flush]["finalize_ms"])
                if not same_words(fin[flush]["text"], fin["1.0"]["text"]):
                    mismatched[flush].append(clip["id"])
        lines.append(
            "| "
            + " | ".join(
                [
                    clip["id"],
                    clip["kind"],
                    clip["voice"],
                    str(clip["gap_ms"] or "-"),
                    clip["observe"]["text"],
                    *[ms(None if c is None else c - end) for c in cross],
                    "-" if gap_peak is None else f"{gap_peak:.2f}",
                    "-" if got["done_ms"] is None else str(got["done_ms"]),
                    str(got["false_done"]),
                    cells["firmware"],
                    cells["plain"],
                    cells["hinted"],
                    *[str(fin[f]["finalize_ms"]) if f in fin else "-" for f in flushes],
                ]
            )
            + " |"
        )
    out = {
        "settings": asdict(settings),
        "end_of_turn_ms": {
            name: {
                "median": round(statistics.median(values) * 1000) if values else None,
                "p90": round(float(np.percentile(values, 90)) * 1000)
                if values
                else None,
                "max": round(max(values) * 1000) if values else None,
                "cut_early": summary["cuts"][name],
            }
            for name, values in (
                ("firmware", summary["firmware"]),
                ("plain", summary["plain"]),
                ("hinted", summary["hinted"]),
            )
        },
        "finalize_ms": {
            flush: {
                "median": statistics.median(values) if values else None,
                "max": max(values) if values else None,
                "transcript_changed": mismatched[flush],
            }
            for flush, values in flushes.items()
        },
        "sweep": sweep(results, pcms),
    }
    print("\n".join(lines))
    print(json.dumps(out, indent=1))


def main() -> None:
    if os.environ.get("SLATE_APP", "slate") == "slate":
        raise SystemExit(
            "slate.probe: refusing to run against the live slate app; "
            "set SLATE_APP to an experiment app such as slate-turns-exp"
        )
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("observe", "finalize", "report"))
    parser.add_argument("--clips", type=Path, required=True)
    parser.add_argument("--noise", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "report":
        report(args)
    else:
        asyncio.run(observe(args) if args.command == "observe" else finalize(args))


if __name__ == "__main__":
    main()
