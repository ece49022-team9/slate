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


def make(out: Path, voice: str, kind: str, text: str) -> dict:
    audio = out / f"{kind}-{voice.lower()}.mp3"
    script = out / f"{kind}-{voice.lower()}.json"
    if not audio.exists():
        subprocess.run(
            ["blob", "media", "speech", text, "--output", str(audio), "--voice", voice],
            check=True,
            capture_output=True,
        )
    if not script.exists():
        subprocess.run(
            ["blob", "media", "transcript", str(audio), "--output", str(script)],
            check=True,
            capture_output=True,
        )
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
