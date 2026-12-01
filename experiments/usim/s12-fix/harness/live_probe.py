import argparse
import asyncio
import json
import time
import wave
from array import array
from datetime import UTC, datetime
from pathlib import Path

import websockets

RATE = 16_000
FRAME_BYTES = RATE * 2 // 50
FRAME_NS = 20_000_000
SPEECH_PEAK = 300
AUDIBLE_PEAK = 96


def peak(pcm: bytes) -> int:
    return max(map(abs, array("h", pcm[: len(pcm) - len(pcm) % 2])), default=0)


def clip_pcm(path: Path) -> bytes:
    with wave.open(str(path), "rb") as audio:
        if (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) != (
            RATE,
            1,
            2,
        ):
            raise RuntimeError(f"live_probe: {path} is not 16 kHz mono 16-bit")
        return audio.readframes(audio.getnframes())


class Line:
    def __init__(self, url: str, token: str) -> None:
        self.url = url.replace("https://", "wss://").rstrip("/") + "/api/device/socket"
        self.token = token
        self.mic: list[tuple[int, int]] = []
        self.played: list[tuple[int, int, int]] = []
        self.playhead = 0
        self.events: list[dict] = []
        self.outbox: list[bytes] = []
        self.received = asyncio.Event()

    async def run(self, clip: bytes, settle_s: float, limit_s: float) -> dict:
        async with websockets.connect(
            self.url,
            additional_headers={"Authorization": f"Bearer {self.token}"},
            compression=None,
            max_size=None,
        ) as socket:
            self.socket = socket
            await socket.send(
                json.dumps(
                    {
                        "type": "hello",
                        "rate": RATE,
                        "speaker_rate": RATE,
                        "profile": True,
                    }
                )
            )
            reader = asyncio.create_task(self.read())
            await socket.send(json.dumps({"type": "live"}))
            started = await self.wait_for(lambda e: e.get("type") == "live", 60)
            if started.get("state") != "started":
                raise RuntimeError(f"live_probe: call did not start: {started}")
            pacer = asyncio.create_task(self.pace())
            await self.quiet_for(1.5, 20, after=None)
            asked_ns = time.monotonic_ns()
            for offset in range(0, len(clip), FRAME_BYTES):
                self.outbox.append(
                    clip[offset : offset + FRAME_BYTES].ljust(FRAME_BYTES, b"\0")
                )
            async with asyncio.timeout(30):
                while self.outbox:
                    await asyncio.sleep(0.02)
            sent_ns = time.monotonic_ns()
            await self.quiet_for(settle_s, limit_s, after=sent_ns)
            await socket.send(json.dumps({"type": "hangup"}))
            ended = await self.wait_for(
                lambda e: e.get("type") == "live" and e.get("state") == "ended", 60
            )
            pacer.cancel()
            reader.cancel()
            await asyncio.gather(pacer, reader, return_exceptions=True)
        return {
            "call_id": started.get("call_id"),
            "asked_ns": asked_ns,
            "sent_ns": sent_ns,
            "ended": ended,
        }

    async def read(self) -> None:
        async for message in self.socket:
            now = time.monotonic_ns()
            if isinstance(message, bytes):
                duration = len(message) // 2 * 1_000_000_000 // RATE
                start = max(now, self.playhead)
                self.playhead = start + duration
                self.played.append((start, peak(message), duration))
            else:
                event = json.loads(message)
                event["received_ns"] = now
                self.events.append(event)
            self.received.set()

    async def pace(self) -> None:
        silence = b"\0" * FRAME_BYTES
        next_ns = time.monotonic_ns()
        while True:
            pcm = self.outbox.pop(0) if self.outbox else silence
            await self.socket.send(pcm)
            self.mic.append((next_ns + FRAME_NS, peak(pcm)))
            next_ns += FRAME_NS
            await asyncio.sleep(max(0, (next_ns - time.monotonic_ns()) / 1e9))

    async def wait_for(self, check, seconds: float) -> dict:
        async with asyncio.timeout(seconds):
            seen = 0
            while True:
                for event in self.events[seen:]:
                    if check(event):
                        return event
                seen = len(self.events)
                self.received.clear()
                await self.received.wait()

    def last_audible(self, after: int) -> int | None:
        ends = [
            s + d
            for s, level, d in self.played
            if level > AUDIBLE_PEAK and s + d > after
        ]
        return max(ends, default=None)

    async def quiet_for(
        self, seconds: float, limit: float, after: int | None = None
    ) -> None:
        began = time.monotonic_ns()
        floor = began if after is None else after
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            last = self.last_audible(floor)
            if after is None and last is None and time.monotonic_ns() - began < 10e9:
                continue
            if time.monotonic_ns() - (last or floor) >= seconds * 1e9:
                return


def analyze(line: Line, run: dict, expect: list[str], question: str) -> dict:
    asked, sent = run["asked_ns"], run["sent_ns"]
    loud = [
        ns
        for ns, level in line.mic
        if asked <= ns - FRAME_NS < sent + FRAME_NS and level > SPEECH_PEAK
    ]
    speech_end = max(loud) if loud else None
    after = [
        (s, level, d)
        for s, level, d in line.played
        if speech_end and s + d > speech_end
    ]
    audible = [(s, d) for s, level, d in after if level > AUDIBLE_PEAK]
    first = audible[0][0] if audible else None
    complete = audible[-1][0] + audible[-1][1] if audible else None
    report = run["ended"].get("report") or {}
    users = [w for w in report.get("words", []) if w["role"] == "User"]
    asked_ms = min((w["start_ms"] for w in users), default=0)
    slate = "".join(
        w["text"]
        for w in report.get("words", [])
        if w["role"] == "Slate" and w["start_ms"] >= asked_ms
    )
    heard = "".join(w["text"] for w in users)
    delegations = [d for d in report.get("delegations", []) if not d.get("withdrawn")]
    first_ms = (first - speech_end) / 1e6 if first and speech_end else None
    complete_ms = (complete - speech_end) / 1e6 if complete and speech_end else None
    return {
        "question": question,
        "call_id": run["call_id"],
        "user_heard": " ".join(heard.split()),
        "slate_spoken": " ".join(slate.split()),
        "first_audio_ms": round(first_ms) if first_ms is not None else None,
        "complete_audio_ms": round(complete_ms) if complete_ms is not None else None,
        "delegations": len(delegations),
        "delegation_requests": [d.get("request") for d in delegations],
        "delegation_replies": [d.get("reply") for d in delegations],
        "delegation_errors": [d.get("error") for d in delegations if d.get("error")],
        "correct": bool(expect)
        and any(token.casefold() in slate.casefold() for token in expect),
        "speech_end_found": speech_end is not None,
        "report_seconds": report.get("seconds"),
        "report": report,
        "timeline": {
            "asked_ns": asked,
            "sent_ns": sent,
            "speech_end_ns": speech_end,
            "loud_mic_ms": [round((ns - asked) / 1e6) for ns, level in line.mic if level > SPEECH_PEAK],
            "played": [
                [round((s - asked) / 1e6), level, round(d / 1e6)]
                for s, level, d in line.played
            ],
        },
        "events": [
            e
            for e in line.events
            if e.get("type") != "said" and e.get("type") != "heard"
        ],
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--clip", required=True)
    parser.add_argument("--question", required=True)
    parser.add_argument("--expect", default="")
    parser.add_argument("--settle", type=float, default=6.0)
    parser.add_argument("--limit", type=float, default=90.0)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    token = json.loads(Path(args.token_file).read_text())["device_token"]
    line = Line(args.url, token)
    run = await line.run(clip_pcm(Path(args.clip)), args.settle, args.limit)
    result = analyze(line, run, [t for t in args.expect.split("|") if t], args.question)
    result["at"] = datetime.now(UTC).isoformat()
    Path(args.out).write_text(json.dumps(result, indent=2))
    shown = {
        k: result[k]
        for k in (
            "question",
            "user_heard",
            "slate_spoken",
            "first_audio_ms",
            "complete_audio_ms",
            "delegations",
            "correct",
        )
    }
    print(json.dumps(shown))


if __name__ == "__main__":
    asyncio.run(main())
