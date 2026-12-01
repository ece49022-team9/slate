import argparse
import json
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VOICES_PATH = ROOT / "firmware/wake/voices.json"
DEFAULT_OUT = ROOT / "tests/wake_clips"

DELIVERY_PROMPTS = {
    "Alice": "[whispers] Hey Slate.",
    "Bill": "[tired] Hey, Slate.",
    "Charlie": "[excited] Hey Slate!",
    "Daniel": "Hey, Slate,",
    "Eric": "[sighs] Hey Slate.",
    "Jessica": "[excited] Hey, Slate!",
    "River": "Hey... Slate.",
    "Sarah": "[whispers] Hey, Slate.",
}

COMMAND_PROMPTS = {
    "Alice": "Hey Slate, what time is it?",
    "Bill": "Hey Slate, check the weather today.",
    "Charlie": "Hey Slate, set a timer for five minutes.",
    "Daniel": "Hey Slate, what is on my calendar?",
    "Eric": "Hey Slate, remind me to call home.",
    "Jessica": "Hey Slate, how does tomorrow look?",
    "River": "Hey Slate, read my latest message.",
    "Sarah": "Hey Slate, turn on the desk light.",
}

DECOYS = [
    "hey slay",
    "hey Kate",
    "hey state",
    "hey plate",
    "hey late",
    "hey Nate",
    "hey sleigh",
    "hey Siri",
    "hey Google",
    "Alexa",
    "slate",
    "clean slate",
    "today's date",
    "what's the date",
    "hey there",
    "hey great",
    "hey eight",
    "stay late",
    "hello slate",
    "hey skate",
]

TALK_SENTENCES = [
    "The weather today looks clear with a light breeze from the west.",
    "Could you remind me to call my sister after dinner tonight?",
    "We should leave a little early because traffic gets heavy on the bridge.",
    "The library closes at eight, so return the books before then.",
    "I think the meeting moved to Thursday afternoon at three.",
    "Grab some milk, eggs, and bread on the way home please.",
    "That movie was longer than I expected but the ending was great.",
    "Let me know when the package arrives at the front desk.",
    "Coffee on the porch sounds wonderful before the morning rush starts.",
    "Our train leaves from platform four in about twenty minutes.",
    "Please double check the battery level before we pack the bag.",
    "She finished reading the whole chapter on the flight back home.",
]


def norm_words(text: str) -> list[str]:
    cleaned = re.sub(r"\[[^\]]*\]", " ", text.lower())
    cleaned = cleaned.replace("8", "eight")
    return re.findall(r"[a-z0-9']+", cleaned)


def transcript_ok(kind: str, expected_text: str, heard_text: str, variant: str) -> bool:
    got = norm_words(heard_text)
    want = norm_words(expected_text)
    if not got:
        return False
    if kind == "wake":
        for i in range(len(got) - 1):
            if got[i] == "hey" and got[i + 1] in {"slate", "slates"}:
                if variant == "command":
                    return len(got) >= i + 4
                return len(got) <= 3
        return False
    if kind == "decoy":
        for i in range(len(got) - 1):
            if got[i] == "hey" and got[i + 1] in {"slate", "slates"}:
                return False
        if expected_text in {"slate", "clean slate", "hello slate"}:
            return got == want
        if "slate" in got or "slates" in got:
            return False
        first_got = got[0].split("'")[0]
        first_want = want[0].split("'")[0]
        return first_got == first_want
    if "slate" in got or "slates" in got:
        return False
    overlap = sum(1 for w in want if w in set(got))
    return overlap >= max(2, int(0.6 * len(want)))


def fallback_prompts(kind: str, text: str, variant: str) -> list[str]:
    if kind == "wake" and variant == "delivery":
        return [
            text,
            "Hey, Slate,",
            "Hey, Slate.",
            "Hey Slate!",
            "Hey, Slate?",
            "Hey... Slate.",
        ]
    if kind == "wake" and variant == "plain":
        return [
            "Hey Slate.",
            "Hey, Slate,",
            "Hey, Slate.",
            "Hey Slate!",
            "Hey, Slate?",
            "Hey... Slate.",
        ]
    if kind == "decoy" and text == "hey slay":
        return ["Hey slay.", "Hey, slay!", "Hey slay", "Hey, slay,", "Hey slay?"]
    if kind == "decoy" and text == "hey sleigh":
        return [
            "Hey sleigh.",
            "Hey, sleigh!",
            "Hey sleigh",
            "Hey, sleigh,",
            "Hey sleigh?",
        ]
    return [text, f"{text}.", f"{text}!", f"{text},", f"{text}?"]


def generate_and_verify_one(spec: dict, out_dir: Path) -> dict:
    wav_path = out_dir / spec["file"]
    prompts = fallback_prompts(
        spec["kind"], spec["prompt"], spec.get("variant", "plain")
    )
    last_transcript = ""
    with tempfile.TemporaryDirectory(prefix="slate-clip-") as tmp:
        tmp_dir = Path(tmp)
        if wav_path.exists():
            cached_tr = tmp_dir / "existing.json"
            subprocess.run(
                [
                    "blob",
                    "media",
                    "transcript",
                    str(wav_path),
                    "--out",
                    str(cached_tr),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            tr_data = json.loads(cached_tr.read_text())
            existing_text = str(tr_data.get("text", "")).strip()
            if transcript_ok(
                spec["kind"],
                spec["text"],
                existing_text,
                spec.get("variant", "plain"),
            ):
                return {
                    k: v
                    for k, v in {
                        **spec,
                        "prompt_used": spec["prompt"],
                        "transcript": existing_text,
                    }.items()
                    if k != "reuse"
                }
        for attempt, prompt in enumerate(prompts):
            mp3_path = tmp_dir / f"try_{attempt}.mp3"
            tr_path = tmp_dir / f"try_{attempt}.json"
            subprocess.run(
                [
                    "blob",
                    "media",
                    "speech",
                    prompt,
                    "--voice",
                    spec["voice"],
                    "--out",
                    str(mp3_path),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [
                    "blob",
                    "media",
                    "transcript",
                    str(mp3_path),
                    "--out",
                    str(tr_path),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            tr = json.loads(tr_path.read_text())
            last_transcript = str(tr.get("text", "")).strip()
            if transcript_ok(
                spec["kind"],
                spec["text"],
                last_transcript,
                spec.get("variant", "plain"),
            ):
                wav_path.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-i",
                        str(mp3_path),
                        "-ar",
                        "16000",
                        "-ac",
                        "1",
                        "-c:a",
                        "pcm_s16le",
                        "-loglevel",
                        "error",
                        str(wav_path),
                    ],
                    check=True,
                )
                return {
                    k: v
                    for k, v in {
                        **spec,
                        "prompt_used": prompt,
                        "transcript": last_transcript,
                    }.items()
                    if k != "reuse"
                }
    raise RuntimeError(
        f"slate.clips: failed transcript check for {spec['file']} ({spec['voice']} "
        f"{spec['text']!r}): got {last_transcript!r}"
    )


def build_held_out_specs(held_out: list[str]) -> dict[str, list[dict]]:
    wake_specs = []
    idx = 0
    for voice in held_out:
        for variant, text, prompt in (
            ("plain", "hey slate", "Hey Slate."),
            ("delivery", "hey slate", DELIVERY_PROMPTS[voice]),
            ("command", COMMAND_PROMPTS[voice], COMMAND_PROMPTS[voice]),
        ):
            wake_specs.append(
                {
                    "file": f"wake_{idx:02d}.wav",
                    "kind": "wake",
                    "text": text,
                    "prompt": prompt,
                    "voice": voice,
                    "variant": variant,
                }
            )
            idx += 1

    decoy_specs = []
    for d_idx, phrase in enumerate(DECOYS):
        v1 = held_out[(2 * d_idx) % len(held_out)]
        v2 = held_out[(2 * d_idx + 1) % len(held_out)]
        for pair_offset, voice in enumerate((v1, v2)):
            num = 2 * d_idx + pair_offset
            decoy_specs.append(
                {
                    "file": f"decoy_{num:02d}.wav",
                    "kind": "decoy",
                    "text": phrase,
                    "prompt": phrase,
                    "voice": voice,
                    "variant": "plain",
                }
            )

    talk_specs = []
    for t_idx, sentence in enumerate(TALK_SENTENCES):
        voice = held_out[t_idx % len(held_out)]
        talk_specs.append(
            {
                "file": f"talk_{t_idx:02d}.wav",
                "kind": "talk",
                "text": sentence,
                "prompt": sentence,
                "voice": voice,
                "variant": "plain",
            }
        )

    turn_voices = ["Alice", "Daniel", "Jessica"]
    turn_specs = []
    for q_idx, voice in enumerate(turn_voices):
        turn_specs.append(
            {
                "file": f"turn_query_{q_idx:02d}.wav",
                "kind": "turn_query",
                "text": "What time is it right now?",
                "prompt": "What time is it right now?",
                "voice": voice,
                "variant": "plain",
            }
        )

    return {
        "wake": wake_specs,
        "decoys": decoy_specs,
        "talk": talk_specs,
        "turn_queries": turn_specs,
    }


def generate_held_out_set(out_dir: Path, workers: int = 6) -> dict:
    voices_cfg = json.loads(VOICES_PATH.read_text())
    held_out = [v["name"] for v in voices_cfg["held_out_voices"]]
    train = [v["name"] for v in voices_cfg["train_voices"]]
    if set(held_out) & set(train):
        raise RuntimeError("held_out_voices and train_voices must be disjoint")

    grouped = build_held_out_specs(held_out)
    all_specs = [
        *grouped["wake"],
        *grouped["decoys"],
        *grouped["talk"],
        *grouped["turn_queries"],
    ]

    results_by_file: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {
            pool.submit(generate_and_verify_one, spec, out_dir): spec["file"]
            for spec in all_specs
        }
        for done_count, fut in enumerate(as_completed(futs), 1):
            res = fut.result()
            results_by_file[res["file"]] = res
            print(
                f"  [{done_count}/{len(all_specs)}] {res['file']} ({res['voice']}): "
                f"{res['transcript']!r}",
                flush=True,
            )

    manifest = {
        "voices_file": "firmware/wake/voices.json",
        "held_out_voices": held_out,
        "wake": [results_by_file[s["file"]] for s in grouped["wake"]],
        "decoys": [results_by_file[s["file"]] for s in grouped["decoys"]],
        "talk": [results_by_file[s["file"]] for s in grouped["talk"]],
        "turn_queries": [results_by_file[s["file"]] for s in grouped["turn_queries"]],
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate and transcript-verify held-out Blob speech wake clips."
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()
    manifest = generate_held_out_set(args.output, workers=args.workers)
    print(
        json.dumps(
            {
                "wake": len(manifest["wake"]),
                "decoys": len(manifest["decoys"]),
                "talk": len(manifest["talk"]),
                "turn_queries": len(manifest["turn_queries"]),
            },
            indent=1,
        )
    )


if __name__ == "__main__":
    main()
