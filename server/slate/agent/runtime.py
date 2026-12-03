import argparse
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path
from urllib.request import urlopen

from slate.board import ROOT

SOURCE = ROOT / ".local/hermes"
PROFILE = Path(os.environ.get("SLATE_HERMES_HOME", ROOT / ".local/hermes-home"))
CONFIG = ROOT / "experiments/agent.toml"
GUARD = ROOT / "hermes/slate-guard"
MEMORY_PLUGIN = ROOT / "hermes/slate-memory"
DELEGATION = ROOT / "hermes/slate-delegation"
SEARCH_PLUGIN = ROOT / "hermes/slate-search"
GUARD_HOOK_SECONDS = 600
HERMES_APPROVAL_SECONDS = 30 * 86400
BROWSER = ROOT / ".local/browser.json"
ARCHIVE = ROOT / ".local/hermes-source.tar.gz"
SEARCH_KEY = "PARALLEL_API_KEY"
SEARCH_MODE = "one-shot"
SEARCH_BACKEND = "parallel"
TOOLSETS = [
    "memory",
    "session_search",
    "browser",
    "web",
    "vision",
    "terminal",
    "file",
    "code_execution",
    "skills",
    "todo",
    "delegation",
    "connections",
    "mcp-slate-device",
    "mcp-slate-google",
]
GOOGLE_ENV = (
    "SLATE_GOOGLE_CLIENT_ID",
    "SLATE_GOOGLE_CLIENT_SECRET",
    "SLATE_GOOGLE_REFRESH_TOKEN",
)
SUBAGENTS = {
    "max_concurrent_children": 4,
    "max_spawn_depth": 1,
    "subagent_auto_approve": False,
}


def settings() -> dict:
    cfg = tomllib.loads(CONFIG.read_text())["hermes"]
    cfg["model"] = os.getenv("SLATE_MODEL", cfg["model"])
    cfg["provider"] = os.getenv("SLATE_PROVIDER", cfg["provider"])
    return cfg


def command() -> list[str]:
    return ["uv", "tool", "run", "--from", f"uv=={settings()['uv_version']}", "uv"]


def searches_through_hermes() -> bool:
    return bool(os.getenv(SEARCH_KEY))


def search_environment() -> dict[str, str]:
    return {"PARALLEL_SEARCH_MODE": SEARCH_MODE} if searches_through_hermes() else {}


def configure_tools(config: dict) -> None:
    config.setdefault("platform_toolsets", {})["api_server"] = list(TOOLSETS)
    if searches_through_hermes():
        config["web"] = {
            **config.get("web", {}),
            "search_backend": SEARCH_BACKEND,
            "keyless_rescue": False,
        }
    elif config.get("web", {}).get("search_backend") == SEARCH_BACKEND:
        config["web"] = {
            key: value
            for key, value in config["web"].items()
            if key not in ("search_backend", "keyless_rescue")
        }
        if not config["web"]:
            del config["web"]
    config.setdefault("terminal", {})["backend"] = "modal"
    config.setdefault("bot_desktop", {})["placement"] = "gateway"
    browser = config.setdefault("browser", {})
    if BROWSER.exists():
        browser["cdp_url"] = json.loads(BROWSER.read_text())["cdp_url"]
    else:
        browser.pop("cdp_url", None)
    plugins = config.setdefault("plugins", {})
    plugins["hook_callback_timeout"] = GUARD_HOOK_SECONDS
    enabled = plugins.setdefault("enabled", [])
    for plugin in ("slate-guard", "slate-delegation", "slate-search"):
        if plugin not in enabled:
            enabled.append(plugin)
    config.setdefault("delegation", {}).update(SUBAGENTS)
    memory_cfg = config.setdefault("memory", {})
    memory_cfg["provider"] = "slate-memory"
    memory_cfg.setdefault("memory_enabled", True)
    memory_cfg.setdefault("user_profile_enabled", True)
    if drive_path := os.getenv("SLATE_MEMORY_DRIVE"):
        plugins.setdefault("slate-memory", {})["drive_path"] = drive_path
    server = config.setdefault("mcp_servers", {}).setdefault("slate-device", {})
    server.update({"command": sys.executable, "args": ["-m", "slate.agent.device_mcp"]})
    env = server.setdefault("env", {})
    env.update(
        SLATE_DEVICE_MODE=os.getenv("SLATE_DEVICE_MODE", "monty"),
        SLATE_DEVICE_URL=os.getenv("SLATE_DEVICE_URL", "http://127.0.0.1:8000"),
    )
    for name in (
        "SLATE_PUBLIC_URL",
        "PYTHONPATH",
        "MODAL_TOKEN_ID",
        "MODAL_TOKEN_SECRET",
    ):
        if value := os.getenv(name):
            env[name] = value
    google = config["mcp_servers"].setdefault("slate-google", {})
    google.update({"command": sys.executable, "args": ["-m", "slate.agent.google_mcp"]})
    google["env"] = {name: f"${{{name}}}" for name in GOOGLE_ENV}
    for name in ("PYTHONPATH", "SLATE_TIME_ZONE"):
        if value := os.getenv(name):
            google["env"][name] = value
    config.setdefault("tools", {}).setdefault("tool_search", {})["enabled"] = "off"
    if profile := os.getenv("MODAL_PROFILE"):
        server["env"]["MODAL_PROFILE"] = profile


def point_browser() -> None:
    path = PROFILE / "config.yaml"
    if not path.exists():
        return
    config = json.loads(path.read_text())
    browser = config.setdefault("browser", {})
    if BROWSER.exists():
        browser["cdp_url"] = json.loads(BROWSER.read_text())["cdp_url"]
    else:
        browser.pop("cdp_url", None)
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(config, indent=2))
    pending.replace(path)


def install_guard() -> None:
    target = PROFILE / "plugins/slate-guard"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(GUARD / "plugin.yaml", target / "plugin.yaml")
    shutil.copyfile(GUARD / "__init__.py", target / "__init__.py")
    shutil.copyfile(ROOT / "server/slate/agent/guard.py", target / "policy.py")
    search = PROFILE / "plugins/slate-search"
    search.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SEARCH_PLUGIN / "plugin.yaml", search / "plugin.yaml")
    shutil.copyfile(SEARCH_PLUGIN / "__init__.py", search / "__init__.py")
    shutil.copyfile(ROOT / "server/slate/agent/search_cap.py", search / "cap.py")


def install_memory_provider(profile: Path | None = None) -> None:
    target = (profile or PROFILE) / "plugins/slate-memory"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(MEMORY_PLUGIN / "plugin.yaml", target / "plugin.yaml")
    shutil.copyfile(MEMORY_PLUGIN / "__init__.py", target / "__init__.py")
    for name in ("drive.py", "extract.py", "dream.py"):
        shutil.copyfile(ROOT / "server/slate/memory" / name, target / name)


def install_delegation() -> None:
    target = PROFILE / "plugins/slate-delegation"
    target.mkdir(parents=True, exist_ok=True)
    for name in ("plugin.yaml", "__init__.py"):
        shutil.copyfile(DELEGATION / name, target / name)


def write_profile(key: str, host: str = "127.0.0.1") -> None:
    path = PROFILE / "config.yaml"
    config = json.loads(path.read_text()) if path.exists() else {}
    cfg = settings()
    config.update(
        model={"default": cfg["model"], "provider": cfg["provider"]},
        agent={"max_turns": "unlimited", "execution_guidance": False},
        auth={"adopt_external_logins": False},
    )
    config.setdefault("approvals", {})["timeout"] = HERMES_APPROVAL_SECONDS
    config.setdefault("browser", {})["backend"] = "off"
    config.setdefault("gateway", {})["api_server"] = {
        "enabled": True,
        "host": host,
        "port": 8642,
        "key": key,
    }
    configure_tools(config)
    install_guard()
    install_memory_provider()
    install_delegation()
    path.write_text(json.dumps(config, indent=2))


def environment() -> dict[str, str]:
    env = dict(os.environ, HERMES_HOME=str(PROFILE), **search_environment())
    env.pop("VIRTUAL_ENV", None)
    if settings()["provider"] == "openai-codex":
        env.pop("OPENAI_API_KEY", None)
        env.pop("OPENROUTER_API_KEY", None)
    return env


def verify_source() -> None:
    marker = SOURCE / ".slate-revision"
    if marker.exists():
        revision = marker.read_text().strip()
    elif (SOURCE / ".git").exists():
        revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=SOURCE, text=True
        ).strip()
    else:
        raise RuntimeError(
            "Hermes cache is unverified; remove .local/hermes "
            "and rerun make agent-setup"
        )
    if revision != settings()["revision"]:
        raise RuntimeError(
            "Hermes cache has a different revision; remove .local/hermes "
            "and rerun make agent-setup"
        )


def setup() -> None:
    os.umask(0o077)
    cfg = settings()
    ARCHIVE.parent.mkdir(parents=True, exist_ok=True)
    if (
        not ARCHIVE.exists()
        or hashlib.sha256(ARCHIVE.read_bytes()).hexdigest() != cfg["source_sha256"]
    ):
        url = (
            f"https://codeload.github.com/{cfg['repository']}/tar.gz/{cfg['revision']}"
        )
        with urlopen(url, timeout=120) as response:
            ARCHIVE.write_bytes(response.read())
    if hashlib.sha256(ARCHIVE.read_bytes()).hexdigest() != cfg["source_sha256"]:
        raise RuntimeError("Hermes source checksum does not match the pinned revision")
    if not SOURCE.exists():
        with tarfile.open(ARCHIVE) as source:
            for member in source.getmembers():
                parts = Path(member.name).parts
                if len(parts) > 1:
                    member.name = str(Path("hermes", *parts[1:]))
                    source.extract(member, ARCHIVE.parent, filter="data")
        (SOURCE / ".slate-revision").write_text(cfg["revision"])
    verify_source()
    subprocess.run(
        [
            *command(),
            "sync",
            "--frozen",
            "--python",
            cfg["python"],
            "--no-dev",
            "--extra",
            "messaging",
            "--extra",
            "mcp",
        ],
        cwd=SOURCE,
        check=True,
    )
    PROFILE.mkdir(parents=True, exist_ok=True)
    key = PROFILE / "api-key"
    if not key.exists():
        key.write_text(secrets.token_urlsafe(32))
    write_profile(key.read_text().strip())
    subprocess.run(
        [*command(), "run", "--no-sync", "hermes", "pm", "install", "agent-browser"],
        cwd=SOURCE,
        env=environment(),
        check=True,
    )
    subprocess.run(
        [
            *command(),
            "run",
            "--no-sync",
            "python",
            "-c",
            "import pm; pm.sync_venv(['messaging', 'mcp', 'modal', 'parallel-web'], "
            "explicit=True)",
        ],
        cwd=SOURCE,
        env=environment(),
        check=True,
    )
    print("slate.agent: pinned Hermes installed; private profile configured")
    if not (PROFILE / "auth.json").exists():
        print("slate.agent: run make agent-login to authorize your subscription")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["setup", "start", "login"])
    args = parser.parse_args()
    if args.command == "setup":
        setup()
        return
    verify_source()
    if args.command == "start":
        write_profile((PROFILE / "api-key").read_text().strip())
    hermes_args = (
        ["gateway", "run", "--replace"]
        if args.command == "start"
        else ["auth", "add", "openai-codex"]
    )
    subprocess.run(
        [*command(), "run", "--no-sync", "hermes", *hermes_args],
        cwd=SOURCE,
        env=environment(),
        check=True,
    )


if __name__ == "__main__":
    main()
