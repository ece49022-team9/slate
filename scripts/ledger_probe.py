import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import numpy as np
import soxr
from slate.board import ROOT
from slate.stack import APP
from slate.voice.audio import SAMPLE_RATE, read_wav
from slate.voice.device import DEVICE_RATE, ProtocolDevice, cloud

EVIDENCE = ROOT / ".local/sprint3/ledger-evidence"
MODAL_ENV = [
    "env",
    "-u",
    "MODAL_TOKEN_ID",
    "-u",
    "MODAL_TOKEN_SECRET",
    "-u",
    "HTTP_PROXY",
    "-u",
    "HTTPS_PROXY",
    "-u",
    "ALL_PROXY",
    "-u",
    "http_proxy",
    "-u",
    "https_proxy",
    "-u",
    "all_proxy",
    "MODAL_PROFILE=sudarshan-1",
]


class Probe:
    def __init__(self, name: str) -> None:
        self.name = name
        self.url, self.token = cloud()
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        self.path = EVIDENCE / f"{name}.jsonl"
        self.path.write_text("")
        self.failures: list[str] = []
        self.write("probe started", app=APP, url=self.url, revision=revision())

    def write(self, label: str, /, **fields) -> None:
        entry = {
            "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "event": label,
            **fields,
        }
        with self.path.open("a") as log:
            log.write(json.dumps(entry) + "\n")
        print(f"[{self.name}] {label} {json.dumps(fields)[:400]}", flush=True)

    def log(self, entry: dict) -> None:
        entry = dict(entry)
        entry.pop("at", None)
        self.write(entry.pop("kind"), **entry)

    def device(self, played: bool = True, approve: bool = False) -> ProtocolDevice:
        return ProtocolDevice(
            self.url, self.token, played=played, approve=approve, log=self.log
        )

    def check(self, ok: bool, claim: str, **detail) -> None:
        self.write("check passed" if ok else "check FAILED", claim=claim, **detail)
        if not ok:
            self.failures.append(claim)

    async def ledger(self) -> dict:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(
                self.url.rstrip("/") + "/api/tasks",
                headers={"Authorization": f"Bearer {self.token}"},
            )
            response.raise_for_status()
            return response.json()

    async def task(self, task_id: str) -> dict:
        for task in (await self.ledger())["tasks"]:
            if task["id"] == task_id:
                return task
        raise LookupError(task_id)

    async def new_tasks(self, before: set[str], count: int = 1, seconds=120) -> list:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            found = [
                task
                for task in (await self.ledger())["tasks"]
                if task["id"] not in before
            ]
            if len(found) >= count:
                return found
            await asyncio.sleep(2)
        raise TimeoutError("no new task in the ledger")

    async def until(self, task_id: str, check, seconds: float) -> dict:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            task = await self.task(task_id)
            if check(task):
                return task
            await asyncio.sleep(2)
        raise TimeoutError(f"task {task_id} never reached the expected state")

    def finish(self) -> None:
        self.write("probe finished", failures=self.failures)
        if self.failures:
            sys.exit(1)


def revision() -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True
    ).strip()


def spoken(text: str) -> bytes:
    with tempfile.TemporaryDirectory() as scratch:
        aiff, wav = Path(scratch) / "say.aiff", Path(scratch) / "say.wav"
        subprocess.run(["say", "-r", "170", "-o", str(aiff), text], check=True)
        subprocess.run(
            ["afconvert", "-f", "WAVE", "-d", f"LEI16@{SAMPLE_RATE}", "-c", "1"]
            + [str(aiff), str(wav)],
            check=True,
        )
        pcm = np.frombuffer(read_wav(wav.read_bytes()), dtype="<i2")
    resampled = soxr.resample(pcm, SAMPLE_RATE, DEVICE_RATE).astype("<i2")
    padding = np.zeros(DEVICE_RATE // 2, dtype="<i2")
    return np.concatenate([padding, resampled, padding]).tobytes()


def ids(state: dict) -> set[str]:
    return {task["id"] for task in state["tasks"]}


def text_of(events: list[dict]) -> str:
    return next((e["text"] for e in reversed(events) if e["type"] == "reply"), "")


async def background(probe: Probe) -> None:
    before = ids(await probe.ledger())
    device = probe.device()
    await device.connect()
    started = time.time()
    events = await device.talk(
        spoken(
            "In the background, open the Wikipedia articles for the ten most "
            "populous cities in the United States one at a time in the browser, "
            "and tell me their total population. This is read only."
        )
    )
    reply = text_of(events)
    probe.check("Started in the background" in reply, "acceptance spoken", reply=reply)
    (task,) = await probe.new_tasks(before)
    accepted = next(e for e in task["history"] if e["event"] == "accepted")["at"]
    ack = next(
        e["received_at"]
        for e in events
        if e["type"] == "reply" and "Started in the background" in e["text"]
    )
    probe.check(
        accepted <= ack,
        "acceptance written before it was spoken",
        written=accepted,
        spoken=ack,
    )
    events = await device.talk(spoken("What is seven plus five?"))
    reply = text_of(events)
    probe.check(
        "12" in reply or "twelve" in reply.lower(),
        "second turn answered while the task runs",
        reply=reply,
        task_state=(await probe.task(task["id"]))["state"],
    )
    await device.drop()
    probe.write("socket dropped", task_state=(await probe.task(task["id"]))["state"])
    done = await probe.until(
        task["id"], lambda t: t["state"] not in ("accepted", "running"), 400
    )
    probe.check(
        done["state"] == "finished" and time.time() - started > 60,
        "task ran over a minute and finished while the device was away",
        state=done["state"],
        seconds=round(time.time() - started),
        outcome=done["outcome"],
    )
    probe.check(done["spoken_at"] is None, "not spoken while disconnected")
    await asyncio.sleep(5)
    first_delivery = done["delivery_id"] + "-1"
    device.drop_on_audio = first_delivery
    await device.connect()
    await device.wait(lambda: device.socket is None, 120)
    probe.check(
        (await probe.task(task["id"]))["spoken_at"] is None,
        "a delivery cut off mid-audio stays unspoken",
    )
    await device.connect()
    replay = await device.wait(
        lambda: next(
            (
                h
                for h in device.heard.values()
                if h.replay
                and h.played_at
                and h.delivery_id.startswith(done["delivery_id"] + "-")
            ),
            None,
        ),
        180,
    )
    spoken_task = await probe.until(task["id"], lambda t: t["spoken_at"], 60)
    probe.check(
        replay.delivery_id != first_delivery and replay.replay,
        "replay is its own delivery with its own id",
        first=first_delivery,
        replay=replay.delivery_id,
        turn=replay.turn_id,
    )
    probe.check(
        spoken_task["spoken_at"] >= replay.played_at - 0.5,
        "marked spoken only after the played receipt",
        played_sent=replay.played_at,
        spoken_at=spoken_task["spoken_at"],
    )
    probe.check(
        replay.kind == "completed", "replay latched completed", kind=replay.kind
    )
    await asyncio.sleep(45)
    await device.drop()
    await device.connect()
    await asyncio.sleep(40)
    deliveries = [
        h
        for h in device.heard.values()
        if h.delivery_id.startswith(done["delivery_id"])
    ]
    played = [h for h in deliveries if h.played_at]
    probe.check(
        len(played) == 1,
        "exactly one spoken result",
        deliveries=[(h.delivery_id, h.replay, bool(h.played_at)) for h in deliveries],
    )
    probe.write("ledger record", task=await probe.task(task["id"]))
    await device.close()


async def failure(probe: Probe) -> None:
    before = ids(await probe.ledger())
    device = probe.device()
    await device.connect()
    events = await device.talk(
        spoken(
            "In the background, open the web page slate ledger probe dot invalid "
            "in the browser and tell me what it says. This is read only."
        )
    )
    probe.write("turn reply", reply=text_of(events))
    (task,) = await probe.new_tasks(before)
    done = await probe.until(
        task["id"], lambda t: t["state"] not in ("accepted", "running"), 300
    )
    heard = await device.wait(
        lambda: next(
            (
                h
                for h in device.heard.values()
                if h.delivery_id.startswith(done["delivery_id"]) and h.played_at
            ),
            None,
        ),
        120,
    )
    probe.check(
        done["state"] in ("failed", "unverified")
        and ("failed" in heard.text or "not confirmed" in heard.text)
        and heard.kind == "unsuccessful",
        "failure spoken as failure",
        state=done["state"],
        outcome=done["outcome"],
        spoken=heard.text,
        kind=heard.kind,
    )
    await probe.until(task["id"], lambda t: t["spoken_at"], 30)
    await device.close()


async def restart(probe: Probe) -> None:
    before = ids(await probe.ledger())
    device = probe.device(approve=True)
    await device.connect()
    events = await device.talk(
        spoken(
            "In the background, use the terminal to run sleep 240 and then create "
            "the file slate note dot t x t containing hello. Writing the file "
            "changes something, so it is not read only."
        )
    )
    probe.write("turn reply", reply=text_of(events))
    events = await device.talk(
        spoken(
            "Also in the background, open the Wikipedia articles for the twenty "
            "most populous cities in the United States one at a time in the "
            "browser and tell me their total population. This one is read only."
        )
    )
    probe.write("turn reply", reply=text_of(events))
    tasks = await probe.new_tasks(before, count=2)
    probe.write(
        "tasks before restart",
        tasks=[(t["id"], t["read_only"], t["state"]) for t in tasks],
    )
    action = next(t for t in tasks if not t["read_only"])
    deadline = time.monotonic() + 240
    granted = []
    while time.monotonic() < deadline and not granted:
        granted = [
            a
            for a in (await probe.ledger())["approvals"]
            if a["task_id"] == action["id"] and a["state"] == "approved"
        ]
        await asyncio.sleep(3)
    probe.check(
        bool(granted),
        "the action's terminal step was approved from the device",
        approvals=granted,
    )
    await asyncio.sleep(10)
    old_boot = (await probe.ledger())["boot"]
    await device.drop()
    container = restart_container()
    probe.write("container stopped", container=container, old_boot=old_boot)
    state = {"boot": old_boot}
    for _ in range(90):
        try:
            state = await probe.ledger()
            if state["boot"] != old_boot:
                break
        except httpx.HTTPError:
            pass
        await asyncio.sleep(5)
    probe.check(state["boot"] != old_boot, "a new boot took over", boot=state["boot"])
    interrupted = await probe.until(
        action["id"], lambda t: t["state"] != "running", 180
    )
    for task in tasks:
        current = await probe.task(task["id"])
        probe.write(
            "after restart",
            id=task["id"],
            read_only=task["read_only"],
            state=current["state"],
            attempts=current["attempts"],
            outcome=current["outcome"],
        )
    probe.check(
        interrupted["state"] == "interrupted",
        "action task marked interrupted",
        state=interrupted["state"],
    )
    await device.connect()
    heard = await device.wait(
        lambda: next(
            (
                h
                for h in device.heard.values()
                if h.delivery_id.startswith(interrupted["delivery_id"]) and h.played_at
            ),
            None,
        ),
        180,
    )
    probe.check(
        "interrupted" in heard.text and heard.kind == "interrupted",
        "interruption spoken and latched",
        spoken=heard.text,
        kind=heard.kind,
    )
    reading = next((t for t in tasks if t["read_only"]), None)
    if reading is not None:
        done = await probe.until(
            reading["id"], lambda t: t["state"] not in ("accepted", "running"), 400
        )
        probe.check(
            done["attempts"] >= 2 and done["state"] == "finished",
            "read-only task reran after the restart",
            attempts=done["attempts"],
            state=done["state"],
        )
        await device.wait(
            lambda: any(
                h.delivery_id.startswith(done["delivery_id"]) and h.played_at
                for h in device.heard.values()
            ),
            120,
        )
    await device.close()


def restart_container() -> str:
    listed = subprocess.run(
        [*MODAL_ENV, sys.executable, "-m", "modal", "container", "list", "--json"],
        check=True,
        capture_output=True,
        text=True,
    )
    containers = [c for c in json.loads(listed.stdout) if c["app_name"] == APP]
    container = containers[0]["container_id"]
    subprocess.run(
        [
            *MODAL_ENV,
            sys.executable,
            "-m",
            "modal",
            "container",
            "stop",
            "--yes",
            container,
        ],
        check=True,
    )
    return container


async def schedule(probe: Probe) -> None:
    before_jobs = {job["id"] for job in (await probe.ledger())["jobs"]}
    before = ids(await probe.ledger())
    device = probe.device()
    await device.connect()
    events = await device.talk(
        spoken(
            "In ninety seconds, without me asking again, tell me one fun fact "
            "about octopuses. Schedule it, it is read only."
        )
    )
    probe.write("turn reply", reply=text_of(events))
    state = await probe.ledger()
    jobs = [job for job in state["jobs"] if job["id"] not in before_jobs]
    probe.check(len(jobs) == 1, "one job scheduled", jobs=jobs)
    (task,) = await probe.new_tasks(before, seconds=300)
    probe.check(
        task["kind"] == "scheduled",
        "job fired as a scheduled task",
        task=task["id"],
        due_at=task["due_at"],
        created_at=task["created_at"],
    )
    done = await probe.until(task["id"], lambda t: t["spoken_at"], 300)
    probe.write("scheduled result", outcome=done["outcome"])
    await asyncio.sleep(60)
    fired = [
        t for t in (await probe.ledger())["tasks"] if t.get("job_id") == jobs[0]["id"]
    ]
    probe.check(len(fired) == 1, "fired exactly once", fired=[t["id"] for t in fired])
    await device.close()


async def approval(probe: Probe) -> None:
    device = probe.device()
    await device.connect()
    started = time.time()
    asking = asyncio.create_task(
        device.talk(
            spoken(
                "Use the browser to open donate dot wikimedia dot org, pick the "
                "smallest amount, and click the Donate button. If it needs my "
                "approval, wait for it."
            ),
            seconds=900,
        )
    )
    frame = await device.wait(
        lambda: next((e for e in device.events if e["type"] == "approval"), None), 400
    )
    probe.check(
        "expires_in" not in frame, "the approval frame carries no expiry", frame=frame
    )
    await asyncio.sleep(150)
    record = next(
        a
        for a in (await probe.ledger())["approvals"]
        if a["request_id"] == frame["request_id"]
    )
    probe.check(
        record["state"] == "pending",
        "still pending after 150 s",
        state=record["state"],
        waited=round(time.time() - started),
    )
    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)
    events = await device.talk(spoken("What is seven plus five?"))
    record = next(
        a
        for a in (await probe.ledger())["approvals"]
        if a["request_id"] == frame["request_id"]
    )
    probe.check(
        record["state"] == "cancelled",
        "a new turn supersedes the waiting approval",
        state=record["state"],
        reply=text_of(events),
    )
    await device.approve(frame["run_id"], frame["request_id"], "once")
    note = await device.wait(
        lambda: next((e for e in device.events if e["type"] == "approval_moot"), None),
        30,
    )
    moots = [
        m
        for m in (await probe.ledger())["moot"]
        if m["request_id"] == frame["request_id"]
    ]
    probe.check(
        bool(note) and len(moots) == 1 and moots[0]["state"] == "cancelled",
        "the late answer is moot and recorded, never acting",
        note=note,
        moots=moots,
    )
    await device.close()


SCENARIOS = {
    "background": background,
    "failure": failure,
    "restart": restart,
    "schedule": schedule,
    "approval": approval,
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("scenario", choices=sorted(SCENARIOS))
    name = parser.parse_args().scenario
    probe = Probe(name)
    try:
        asyncio.run(SCENARIOS[name](probe))
    except Exception as error:
        probe.write("probe crashed", error=repr(error))
        probe.failures.append(repr(error))
    probe.finish()


if __name__ == "__main__":
    main()
