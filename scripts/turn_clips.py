import argparse
import json
import re
import subprocess
from pathlib import Path

VOICES = ["Bella", "Daniel", "Charlie", "River", "Lily", "Brian"]
LINES = {
    "wake_request": "Hey Slate, what time is it right now?",
    "follow_up": "And what about tomorrow morning?",
    "wake_again": "Hey Slate, set a timer for two minutes.",
    "question_answer": "Make it the blue one please.",
    "first_half": "Remind me to call my sister after dinner and",
    "second_half": "pick up the groceries on the way home.",
    "room_talk": "Did you see the game last night, it went to overtime.",
}


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def blob(arguments: list[str]) -> None:
    for attempt in range(3):
        result = subprocess.run(
            ["blob", "media", *arguments], capture_output=True, text=True
        )
        if result.returncode == 0:
            return
        why = result.stderr.strip()
        print(f"slate.turn_clips: {arguments[0]} failed, try {attempt + 1}: {why}")
    raise SystemExit(
        f"slate.turn_clips: blob media {arguments[0]} kept failing for {arguments[1]}"
    )


def make(out: Path, voice: str, kind: str, text: str) -> dict:
    audio = out / f"{kind}-{voice.lower()}.mp3"
    script = out / f"{kind}-{voice.lower()}.json"
    if not audio.exists():
        blob(["speech", text, "--output", str(audio), "--voice", voice])
    if not script.exists():
        blob(["transcript", str(audio), "--output", str(script)])
    heard = json.loads(script.read_text())
    said = [w for w in heard.get("words", []) if words(w.get("text", ""))]
    expected = words(text)
    got = words(heard.get("text", ""))
    missing = [w for w in expected if w not in got]
    return {
        "kind": kind,
        "voice": voice,
        "text": text,
        "file": audio.name,
        "heard": heard.get("text", ""),
        "speech_start_s": said[0]["start"] if said else None,
        "speech_end_s": said[-1]["end"] if said else None,
        "ok": bool(said) and len(missing) <= 1,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    clips = []
    for voice in VOICES:
        for kind, text in LINES.items():
            clip = make(args.out, voice, kind, text)
            print(
                f"slate.turn_clips: {clip['file']} {'ok' if clip['ok'] else 'DROPPED'} "
                f"heard {clip['heard']!r}"
            )
            clips.append(clip)
    manifest = args.out / "manifest.json"
    manifest.write_text(json.dumps({"voices": VOICES, "clips": clips}, indent=1) + "\n")
    print(f"slate.turn_clips: {sum(c['ok'] for c in clips)} of {len(clips)} clips kept")


if __name__ == "__main__":
    main()
