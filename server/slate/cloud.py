import argparse
import asyncio
import hashlib
import json
import logging
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.request
from pathlib import Path

import httpx
import modal

from slate import relay, serving
from slate.agent import runtime
from slate.agent.agent import Agent
from slate.board import ROOT
from slate.memory.dream import run_dream
from slate.memory.drive import MemoryDrive
from slate.stack import APP, SETTINGS

logger = logging.getLogger("slate.cloud")
HERMES = tomllib.loads((ROOT / "experiments/agent.toml").read_text())["hermes"]
SOURCE = "/opt/hermes"
DATA = "/data"
HOME = "/root/hermes-home"
SAVED = Path(DATA) / "hermes"
SAVE_SECONDS = 300
DEVICES = Path(DATA) / "slate/devices.json"
MEMORY = Path(DATA) / "slate/memory"
DEVICES_COMMIT_SECONDS = 2
KEPT_FILES = ("auth.json", "SOUL.md")
KEPT_DIRS = ("memories", "sessions", "skills", "cron", "kanban", "pairing", "hooks")
KEPT_DATABASES = ("state.db", "kanban.db", "response_store.db", "shared-state.db")
LOCAL = SETTINGS
SECRET = f"{APP}-cloud"
LEDGER = f"{APP}-ledger"
GOOGLE_SECRET = "slate-google"
DASHBOARD_PORT = 9119
DASHBOARD_USER = "slate"
WEB_DIST = "/opt/hermes-web"

app = modal.App(APP, include_source=False)
state = modal.Volume.from_name(f"{APP}-hermes", create_if_missing=True)
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install(
        "build-essential",
        "ca-certificates",
        "curl",
        "git",
        "libffi-dev",
        "libopus0",
        "procps",
        "ripgrep",
    )
    .pip_install(f"uv=={HERMES['uv_version']}")
    .add_local_file(runtime.ARCHIVE, "/tmp/hermes.tgz", copy=True)
    .run_commands(
        f"echo '{HERMES['source_sha256']}  /tmp/hermes.tgz' | sha256sum -c",
        f"mkdir -p {SOURCE}",
        f"tar -xzf /tmp/hermes.tgz -C {SOURCE} --strip-components=1",
        f"cd {SOURCE} && uv sync --frozen --python {HERMES['python']} --no-dev "
        "--extra messaging --extra mcp --extra web",
        f"cd {SOURCE} && HERMES_HOME={HOME} uv run --no-sync python -c "
        '"import pm; '
        "pm.sync_venv(['messaging', 'mcp', 'modal', 'web', 'parallel-web'], "
        'explicit=True)"',
        f"HERMES_HOME={HOME} {SOURCE}/.venv/bin/hermes pm install agent-browser",
    )
    .uv_sync(str(ROOT), extra_options="--python 3.12")
    .env(
        {
            "PYTHONPATH": "/opt/slate/server",
            "SLATE_APP": APP,
            "SLATE_LEDGER": f"modal:{LEDGER}",
            "SLATE_TIME_ZONE": os.environ.get(
                "SLATE_TIME_ZONE", "America/Indiana/Indianapolis"
            ),
            "SLATE_DEVICES": f"file:{DEVICES}",
            "SLATE_MEMORY_DRIVE": str(MEMORY),
            "SLATE_WEB": "/opt/slate/web",
            "SLATE_HERMES_HOME": HOME,
            "HERMES_ALLOW_ROOT_GATEWAY": "1",
            "SLATE_DEVICE_URL": "http://127.0.0.1:8000",
            "SLATE_DEVICE_MODE": os.environ.get("SLATE_DEVICE_MODE", "monty"),
            "SLATE_TTS": os.environ.get("SLATE_TTS", "gemini"),
            "HERMES_WEB_DIST": WEB_DIST,
        }
    )
    .add_local_dir(runtime.SOURCE / "hermes_cli/web_dist", WEB_DIST)
    .add_local_dir(ROOT / "server/slate", "/opt/slate/server/slate")
    .add_local_dir(ROOT / "firmware/fonts", "/opt/slate/firmware/fonts")
    .add_local_dir(ROOT / "web/dist", "/opt/slate/web")
    .add_local_dir(ROOT / "hermes", "/opt/slate/hermes")
    .add_local_file(
        ROOT / "experiments/agent.toml", "/opt/slate/experiments/agent.toml"
    )
)


def skip_skill_images(directory: str, names: list[str]) -> list[str]:
    return [name for name in names if Path(name).suffix.lower() == ".png"]


def restore() -> None:
    for name in (*KEPT_FILES, *KEPT_DATABASES):
        if (SAVED / name).exists():
            shutil.copyfile(SAVED / name, runtime.PROFILE / name)
    for name in KEPT_DIRS:
        if (SAVED / name).exists():
            shutil.copytree(
                SAVED / name,
                runtime.PROFILE / name,
                dirs_exist_ok=True,
                ignore=skip_skill_images if name == "skills" else None,
            )
    for path in (runtime.PROFILE / "skills").rglob("*"):
        if path.is_file() and path.suffix.lower() == ".png":
            path.unlink()
            logger.info("slate.cloud: removed PNG from Hermes skill sync: %s", path)
    logger.info("slate.cloud: restored Hermes state from the volume")


def save() -> None:
    SAVED.mkdir(parents=True, exist_ok=True)
    for name in KEPT_FILES:
        if (runtime.PROFILE / name).exists():
            shutil.copyfile(runtime.PROFILE / name, SAVED / name)
    for name in KEPT_DIRS:
        if (runtime.PROFILE / name).exists():
            shutil.copytree(
                runtime.PROFILE / name,
                SAVED / name,
                dirs_exist_ok=True,
                ignore=skip_skill_images if name == "skills" else None,
            )
    with tempfile.TemporaryDirectory() as scratch:
        for name in KEPT_DATABASES:
            if not (runtime.PROFILE / name).exists():
                continue
            copy = Path(scratch) / name
            with (
                sqlite3.connect(runtime.PROFILE / name) as source,
                sqlite3.connect(copy) as target,
            ):
                source.backup(target)
            shutil.copyfile(copy, SAVED / name)
    state.commit()
    logger.info("slate.cloud: saved Hermes state to the volume")


def memory_fingerprint() -> tuple:
    tracked = (
        MEMORY / ".git/HEAD",
        MEMORY / ".git/refs/heads/main",
        MEMORY / ".slate/dreams.jsonl",
        MEMORY / ".slate/usage.json",
    )
    marks = [path.stat().st_mtime_ns if path.exists() else None for path in tracked]
    conv_dir = MEMORY / ".slate/conversations"
    if conv_dir.is_dir():
        conv_marks = [p.stat().st_mtime_ns for p in sorted(conv_dir.glob("*.jsonl"))]
        marks.append(max(conv_marks) if conv_marks else None)
    else:
        marks.append(None)
    return tuple(marks)


def keep_devices(stopping: threading.Event) -> None:
    committed = None
    committed_memory = None
    while not stopping.wait(DEVICES_COMMIT_SECONDS):
        try:
            changed = DEVICES.stat().st_mtime_ns if DEVICES.exists() else None
            mem_changed = memory_fingerprint()
            if changed != committed or mem_changed != committed_memory:
                state.commit()
                committed = changed
                committed_memory = mem_changed
                logger.info("slate.cloud: committed devices and memory to the volume")
        except Exception:
            logger.exception("slate.cloud: could not commit devices and memory")


def keep_saving(stopping: threading.Event) -> None:
    while not stopping.wait(SAVE_SECONDS):
        try:
            save()
        except Exception:
            logger.exception("slate.cloud: could not save Hermes state")


def wait_for_port(port: int, process: subprocess.Popen, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"slate.cloud: process on port {port} exited early")
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
            return
        except OSError:
            time.sleep(0.5)
    raise RuntimeError(f"slate.cloud: nothing answered on port {port}")


async def warm_up() -> None:
    started = time.monotonic()
    try:
        agent = Agent(
            instructions="Reply with OK. Do not use tools or save memories.",
        )
        try:
            async with asyncio.timeout(120):
                await agent.run("Reply with OK.")
        finally:
            await agent.close()
    except Exception:
        logger.exception("slate.cloud: Hermes warm-up failed; continuing startup")
    else:
        logger.info(
            "slate.cloud: Hermes warm-up took %.1f s", time.monotonic() - started
        )


@app.cls(
    image=image,
    volumes={DATA: state},
    secrets=[modal.Secret.from_name(SECRET), modal.Secret.from_name(GOOGLE_SECRET)],
    min_containers=1,
    max_containers=1,
    nonpreemptible=True,
    timeout=24 * 3600,
    cpu=2,
    memory=4096,
)
@modal.concurrent(max_inputs=200)
class Slate:
    @modal.enter()
    def start(self) -> None:
        logging.basicConfig(level=logging.INFO)
        relay.install()
        runtime.PROFILE.mkdir(parents=True, exist_ok=True)
        restore()
        if not (runtime.PROFILE / "auth.json").exists():
            raise RuntimeError("slate.cloud: no Hermes login; run make cloud-setup")
        runtime.write_profile(os.environ["SLATE_AGENT_KEY"], host="0.0.0.0")
        hermes = [f"{SOURCE}/.venv/bin/hermes"]
        env = {
            name: value
            for name, value in os.environ.items()
            if name
            not in (
                "PYTHONPATH",
                "OPENAI_API_KEY",
                "GEMINI_API_KEY",
                "SLATE_OWNER_KEY",
                "SLATE_DEVICE_TOKEN",
            )
            and (not name.startswith("MODAL_") or name.startswith("MODAL_TOKEN_"))
        }
        env["HERMES_HOME"] = str(runtime.PROFILE)
        env.update(runtime.search_environment())
        self.processes = [
            subprocess.Popen([*hermes, "gateway", "run", "--replace"], env=env),
            subprocess.Popen([sys.executable, "-m", "slate.browser.modal", "run"]),
        ]
        wait_for_port(8642, self.processes[0], 120)
        logger.info("slate.cloud: Hermes gateway ready")
        key = os.environ["SLATE_AGENT_KEY"]
        self.processes.append(
            subprocess.Popen(
                [*hermes, "dashboard", "--no-open", "--host", "0.0.0.0"]
                + ["--port", str(DASHBOARD_PORT)],
                env=env
                | {
                    "HERMES_DASHBOARD_BASIC_AUTH_USERNAME": DASHBOARD_USER,
                    "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": key,
                    "HERMES_DASHBOARD_BASIC_AUTH_SECRET": hashlib.sha256(
                        f"slate-dashboard:{key}".encode()
                    ).hexdigest(),
                },
            )
        )
        asyncio.run(warm_up())
        self.stopping = threading.Event()
        self.saver = threading.Thread(target=keep_saving, args=(self.stopping,))
        self.saver.start()
        self.devices = threading.Thread(target=keep_devices, args=(self.stopping,))
        self.devices.start()

    @modal.web_server(serving.PORT, startup_timeout=60)
    def serve(self) -> None:
        self.processes.append(subprocess.Popen([sys.executable, "-m", "slate.serving"]))

    @modal.web_server(8642, startup_timeout=60)
    def agent(self) -> None:
        logger.info("slate.cloud: exposing the Hermes API behind its key")

    @modal.web_server(DASHBOARD_PORT, startup_timeout=180)
    def dashboard(self) -> None:
        logger.info("slate.cloud: exposing the Hermes dashboard behind its login")

    @modal.exit()
    def stop(self) -> None:
        self.stopping.set()
        self.saver.join()
        self.devices.join()
        for process in reversed(self.processes):
            process.terminate()
        for process in self.processes:
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                logger.error("slate.cloud: pid %s ignored SIGTERM", process.pid)
                process.kill()
        save()


@app.function(
    image=image,
    volumes={DATA: state},
    secrets=[modal.Secret.from_name(SECRET), modal.Secret.from_name(GOOGLE_SECRET)],
    schedule=modal.Cron("0 9 * * *"),
    timeout=600,
)
def nightly_dream() -> dict:
    logging.basicConfig(level=logging.INFO)
    public_url = os.environ.get("SLATE_PUBLIC_URL", "").rstrip("/")
    owner_key = os.environ.get("SLATE_OWNER_KEY", "")
    if public_url and owner_key:
        req = urllib.request.Request(
            f"{public_url}/api/memory/dream",
            data=json.dumps({}).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {owner_key}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=300) as response:
                result = json.loads(response.read().decode("utf-8"))
            logger.info("slate.cloud: nightly dream via service: %s", result.get("id"))
            return result
        except Exception:
            logger.warning(
                "slate.cloud: nightly dream HTTP trigger failed; running on volume",
                exc_info=True,
            )
    state.reload()
    drive = MemoryDrive(MEMORY)
    state_db = SAVED / "state.db"
    result = run_dream(drive, state_db=state_db if state_db.is_file() else None)
    state.commit()
    logger.info("slate.cloud: nightly dream completed directly: %s", result.get("id"))
    return result


def local_settings() -> dict:
    return json.loads(LOCAL.read_text()) if LOCAL.exists() else {}


def setup() -> None:
    os.umask(0o077)
    settings = local_settings()
    settings.setdefault("device_token", secrets.token_urlsafe(32))
    settings.setdefault("agent_key", secrets.token_urlsafe(32))
    settings.setdefault("owner_key", secrets.token_urlsafe(32))
    LOCAL.parent.mkdir(parents=True, exist_ok=True)
    LOCAL.write_text(json.dumps(settings, indent=2))
    profile = os.environ["MODAL_PROFILE"]
    modal_login = tomllib.loads((Path.home() / ".modal.toml").read_text())[profile]
    values = {
        "SLATE_DEVICE_TOKEN": settings["device_token"],
        "SLATE_AGENT_KEY": settings["agent_key"],
        "SLATE_OWNER_KEY": settings["owner_key"],
        "MODAL_TOKEN_ID": modal_login["token_id"],
        "MODAL_TOKEN_SECRET": modal_login["token_secret"],
        "SLATE_PUBLIC_URL": settings.get("url", ""),
        "OPENAI_API_KEY": os.environ["OPENAI_API_KEY"],
        "GEMINI_API_KEY": os.environ["GEMINI_API_KEY"],
    }
    search = os.environ.get("SLATE_SEARCH") or settings.get("search", "parallel")
    if search not in ("parallel", "native"):
        raise RuntimeError(
            f"slate.cloud: SEARCH must be parallel or native, not {search!r}"
        )
    settings["search"] = search
    LOCAL.write_text(json.dumps(settings, indent=2))
    search_key = os.environ.get(runtime.SEARCH_KEY)
    if search_key and search != "native":
        values[runtime.SEARCH_KEY] = search_key
    modal.Secret.objects.delete(SECRET, allow_missing=True)
    modal.Secret.objects.create(SECRET, values)
    saved = {entry.path for entry in state.listdir("/", recursive=True)}
    if "hermes/auth.json" in saved:
        print(f"slate.cloud: secret {SECRET} updated; Hermes login already in Modal")
        return
    login = runtime.PROFILE / "auth.json"
    if not login.exists():
        raise RuntimeError(f"slate.cloud: {login} is missing; run make agent-login")
    with state.batch_upload() as upload:
        upload.put_file(login, "/hermes/auth.json")
    print(f"slate.cloud: secret {SECRET} and Hermes login uploaded")


def deploy() -> None:
    subprocess.run(["npm", "--prefix", str(ROOT / "web"), "run", "build"], check=True)
    command = [shutil.which("modal") or "modal", "deploy", "-m", "slate.cloud"]
    subprocess.run(command, check=True)
    settings = local_settings()
    service = modal.Cls.from_name(APP, "Slate")()
    url = service.serve.get_web_url()
    settings["agent_url"] = service.agent.get_web_url()
    settings["dashboard_url"] = service.dashboard.get_web_url()
    if settings.get("url") != url:
        settings["url"] = url
        LOCAL.write_text(json.dumps(settings, indent=2))
        print("slate.cloud: publishing the service URL to the container secret")
        setup()
        settings = local_settings() | {
            key: settings[key] for key in ("url", "agent_url", "dashboard_url")
        }
        subprocess.run(command, check=True)
    LOCAL.write_text(json.dumps(settings, indent=2))
    print(f"slate.cloud: deployed at {url}")


def dashboard() -> None:
    settings = local_settings()
    if "dashboard_url" not in settings:
        raise RuntimeError("slate.cloud: no dashboard URL; run make cloud-deploy")
    subprocess.run(["pbcopy"], input=settings["agent_key"].encode(), check=True)
    subprocess.run(["open", settings["dashboard_url"]], check=True)
    print(
        f"slate.cloud: opened {settings['dashboard_url']}; sign in as "
        f"{DASHBOARD_USER} with the password now on the clipboard"
    )


def setup_link() -> None:
    settings = local_settings()
    if "url" not in settings:
        raise RuntimeError("slate.cloud: no service URL; run make cloud-deploy")
    request = urllib.request.Request(
        settings["url"].rstrip("/") + "/api/owner/invites",
        method="POST",
        headers={"Authorization": f"Bearer {settings['owner_key']}"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        link = json.loads(response.read())["link"]
    print(f"slate.cloud: open this once within an hour to sign in: {link}")


CHANGE = {"X-Slate-Request": "1"}


def owner_client() -> httpx.Client:
    settings = local_settings()
    if "url" not in settings:
        raise RuntimeError("slate.cloud: no service URL; run make cloud-deploy")
    client = httpx.Client(base_url=settings["url"].rstrip("/"), timeout=60)
    try:
        sign_in(client, settings["owner_key"])
    except BaseException:
        client.close()
        raise
    return client


def sign_in(client: httpx.Client, owner_key: str) -> None:
    invite = client.post(
        "/api/owner/invites", headers={"Authorization": f"Bearer {owner_key}"}
    )
    invite.raise_for_status()
    code = invite.json()["link"].rsplit("#invite=", 1)[1]
    signed = client.post("/api/owner/session", json={"invite": code}, headers=CHANGE)
    signed.raise_for_status()


def sign_out(client: httpx.Client) -> None:
    try:
        signed = client.delete("/api/owner/session", headers=CHANGE)
        signed.raise_for_status()
    except httpx.HTTPError as error:
        print(
            f"slate.cloud: could not sign out the temporary owner session: {error!r}",
            file=sys.stderr,
        )


def said(home: dict) -> str:
    return f"{home['city']}, {home['region']}, {home['country']} ({home['time_zone']})"


def move_home(client: httpx.Client, place: str, device: str | None) -> list[str]:
    found = client.get("/api/places", params={"q": place})
    found.raise_for_status()
    places = found.json()["places"]
    if not places:
        raise RuntimeError(f"slate.cloud: no place called {place!r}")
    chosen = places[0]
    if device in (None, "", "bench"):
        saved = client.put("/api/bench/home", json=chosen, headers=CHANGE)
        saved.raise_for_status()
        return [
            f"slate.cloud: the operator Slate lives in {said(saved.json()['home'])}; "
            f"online={saved.json()['online']}"
        ]
    listed = client.get("/api/devices")
    listed.raise_for_status()
    devices = [
        entry
        for entry in listed.json()
        if device == "all" or device in (entry["id"], entry["name"])
    ]
    if not devices:
        raise RuntimeError(f"slate.cloud: no linked Slate matches {device!r}")
    lines = []
    for entry in devices:
        saved = client.put(
            f"/api/devices/{entry['id']}/home", json=chosen, headers=CHANGE
        )
        saved.raise_for_status()
        lines.append(
            f"slate.cloud: {entry['name']} ({entry['id']}) lives in "
            f"{said(saved.json()['home'])}; online={saved.json()['online']}"
        )
    return lines


def set_home(place: str, device: str | None) -> None:
    client = owner_client()
    try:
        for line in move_home(client, place, device):
            print(line)
    finally:
        sign_out(client)
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = {
        "setup": setup,
        "deploy": deploy,
        "dashboard": dashboard,
        "setup-link": setup_link,
    }
    parser.add_argument("command", choices=[*commands, "home"])
    parser.add_argument("--place")
    parser.add_argument("--device")
    args = parser.parse_args()
    if args.command == "home":
        if not args.place:
            parser.error("home needs --place, such as 'West Lafayette, Indiana'")
        set_home(args.place, args.device)
        return
    commands[args.command]()


if __name__ == "__main__":
    main()
