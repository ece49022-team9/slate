import json
import re
import statistics
import sys

ORDER = ["quick", "lookup", "store", "recall", "device_action", "approval_action", "background", "schedule"]
COLORS = ["blue", "green", "purple", "orange", "red"]


def correct(turn):
    reply = turn["reply"].lower()
    said = turn["said"].lower()
    kind = turn["type"]
    if kind == "quick":
        words = {"seven": 7, "five": 5, "eight": 8, "nine": 9, "twelve": 12, "four": 4, "six": 6, "fifteen": 15, "three": 3}
        a, b = re.findall(r"what is (\w+) plus (\w+)", said)[0]
        return str(words[a] + words[b]) in reply
    if kind == "lookup":
        return bool(re.search(r"\d+ ?(degrees|°)", reply))
    if kind == "store":
        return turn["outcome"] == "completed" and "memory" in [t[0] for t in turn["tools"]]
    if kind == "recall":
        return turn["correct"]
    if kind == "device_action":
        color = next(c for c in COLORS if c in said)
        return color in reply and turn["outcome"] == "completed"
    if kind == "approval_action":
        return turn["approval_ms"] is not None
    if kind == "background":
        return "background" in reply and turn["outcome"] == "completed"
    if kind == "schedule":
        return "scheduled" in reply or "remind" in reply
    return None


def stats(values):
    values = [v for v in values if v is not None]
    if not values:
        return "n/a"
    return f"{statistics.median(values) / 1000:.1f} ({min(values) / 1000:.1f} to {max(values) / 1000:.1f})"


def main():
    turns = [json.loads(line) for path in sys.argv[1:] for line in open(path)]
    turns = [t for t in turns if t["kind"] == "turn" and t["type"] != "warmup"]
    print("| Turn type | Runs | Transcript ready s | Agent first words s | First audio s | Worst first audio s | Correct |")
    print("|---|---|---|---|---|---|---|")
    for kind in ORDER:
        group = [t for t in turns if t["type"] == kind]
        if not group:
            continue
        audio = [t["first_audio_ms"] for t in group]
        if kind == "approval_action":
            audio = [t["first_audio_ms"] for t in group]
        worst = max(a for a in audio if a is not None) / 1000 if any(a is not None for a in audio) else None
        good = sum(1 for t in group if correct(t))
        print(f"| {kind} | {len(group)} | {stats([t['transcript_ms'] for t in group])} | {stats([t['first_words_ms'] for t in group])} | {stats(audio)} | {worst} | {good}/{len(group)} |")


main()
