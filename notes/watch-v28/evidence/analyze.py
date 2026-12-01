import re
import sys

NOISE = (
    "ClientPayloadError",
    "TransferEncodingError",
    "WSServerHandshakeError",
)
ALARM = re.compile(
    r"replaced by a new connection|Device \S+ disconnected|CRITICAL|OOM|out of memory|Killed|exit code|"
    r" -> 5\d\d |\" 5\d\d |Runner terminated|restarting|preempt"
)
text = sys.stdin.read().splitlines()
blocks = []
current = None
for line in text:
    body = line[26:] if re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", line) else line
    if "Traceback (most recent call last)" in body or "Task exception was never retrieved" in body:
        if current is None:
            current = [line]
        else:
            current.append(line)
        continue
    if current is not None:
        if body.startswith((" ", "\t")) or body.strip() == "" or "The above exception" in body or body.startswith(("aiohttp.", "future:", "Traceback")):
            current.append(line)
            continue
        blocks.append(current)
        current = None
    if ALARM.search(body) or re.search(r"\bERROR\b", body):
        print("ALARM", line[:240])
if current:
    blocks.append(current)
for block in blocks:
    joined = "\n".join(block)
    if any(n in joined for n in NOISE):
        print("NOISE", block[0][:19], next((n for n in NOISE if n in joined)))
    else:
        print("TRACE", block[0][:19], (block[-1] if block else "")[:200])
