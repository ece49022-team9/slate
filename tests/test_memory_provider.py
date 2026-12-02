import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

from slate.agent import guard, runtime
from slate.voice.session import reads_only


def _hermes_source() -> Path | None:
    for candidate in (
        runtime.SOURCE,
        Path("/Users/sudarshan/Code/slate/.local/hermes"),
    ):
        if (candidate / "agent/memory_provider.py").is_file() and (
            candidate / ".venv/bin/python"
        ).is_file():
            return candidate
    return None


class MemoryProviderTests(unittest.TestCase):
    def test_guard_and_session_allow_memory_provider_tools(self) -> None:
        for tool in ("memory_search", "memory_read", "memory_save", "memory_forget"):
            self.assertIsNone(guard.review(tool, {}, lambda _: ("", "")))
            self.assertTrue(reads_only(tool))

    def test_runtime_installs_and_configures_memory_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "hermes-home"
            profile.mkdir()
            runtime.install_memory_provider(profile)
            plugin_dir = profile / "plugins/slate-memory"
            for name in (
                "plugin.yaml",
                "__init__.py",
                "drive.py",
                "extract.py",
                "dream.py",
            ):
                self.assertTrue((plugin_dir / name).is_file(), name)
            config: dict = {}
            runtime.configure_tools(config)
            self.assertEqual(config["memory"]["provider"], "slate-memory")
            self.assertTrue(config["memory"]["memory_enabled"])
            self.assertTrue(config["memory"]["user_profile_enabled"])

    def test_provider_lifecycle_async_writes_and_latency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "hermes-home"
            (profile / "memories").mkdir(parents=True)
            (profile / "memories/USER.md").write_text(
                "Name is Sudarshan\n§\nLikes short answers", encoding="utf-8"
            )
            runtime.install_memory_provider(profile)

            shim_agent = types.ModuleType("agent")
            shim_mp = types.ModuleType("agent.memory_provider")

            class _MemoryProvider:
                pass

            class _RecallStatus:
                def __init__(self, provider_label: str, count: int) -> None:
                    self.provider_label = provider_label
                    self.count = count

            def _spawn_context_thread(
                target, *, name: str, daemon: bool = True, args=(), kwargs=None
            ):
                import threading

                return threading.Thread(
                    target=target,
                    args=args,
                    kwargs=kwargs or {},
                    name=name,
                    daemon=daemon,
                )

            shim_mp.MemoryProvider = _MemoryProvider
            shim_mp.RecallStatus = _RecallStatus
            shim_mp.spawn_context_thread = _spawn_context_thread
            shim_agent.memory_provider = shim_mp

            saved_modules = {
                k: sys.modules.get(k)
                for k in ("agent", "agent.memory_provider", "_test_slate_mem")
            }
            try:
                sys.modules["agent"] = shim_agent
                sys.modules["agent.memory_provider"] = shim_mp
                import importlib.util

                plugin_dir = profile / "plugins/slate-memory"
                spec = importlib.util.spec_from_file_location(
                    "_test_slate_mem",
                    plugin_dir / "__init__.py",
                    submodule_search_locations=[str(plugin_dir)],
                )
                assert spec and spec.loader
                mod = importlib.util.module_from_spec(spec)
                sys.modules["_test_slate_mem"] = mod
                spec.loader.exec_module(mod)

                provider = mod.SlateMemoryProvider(config={})
                self.assertEqual(provider.name, "slate-memory")
                self.assertTrue(provider.is_available())
                provider.initialize("sess-1", hermes_home=str(profile))

                t0 = time.perf_counter()
                prompt_block = provider.system_prompt_block()
                prompt_ms = (time.perf_counter() - t0) * 1000
                self.assertIn("Sudarshan", prompt_block)
                self.assertIn("[[preferences/user]]", prompt_block)
                self.assertLess(prompt_ms, 100.0)

                t1 = time.perf_counter()
                save_res = json.loads(
                    provider.handle_tool_call(
                        "memory_save",
                        {
                            "topic": "preferences/coffee",
                            "content": "Prefers iced matcha with oat milk",
                            "explicit": True,
                            "pin_to_index": True,
                        },
                    )
                )
                save_ms = (time.perf_counter() - t1) * 1000
                self.assertTrue(save_res["success"])
                self.assertTrue(save_res["queued"])
                self.assertLess(save_ms, 50.0)

                provider.on_memory_write(
                    "add",
                    "user",
                    "Prefers Celsius for weather",
                    metadata={"session_id": "sess-1"},
                )
                self.assertTrue(provider.flush(timeout=5.0))

                provider.on_turn_start(2, "Remember my locker is 281.")
                provider.sync_turn(
                    "Please remember that my gym locker is 281.",
                    "Got it, I'll remember your gym locker is 281.",
                    session_id="sess-1",
                )

                t2 = time.perf_counter()
                recalled = provider.prefetch("What is my gym locker number?")
                prefetch_ms = (time.perf_counter() - t2) * 1000
                self.assertIn("281", recalled)
                self.assertLess(prefetch_ms, 100.0)
                status = provider.recall_status()
                self.assertIsNotNone(status)
                assert status is not None
                self.assertGreaterEqual(status.count, 1)

                search_res = json.loads(
                    provider.handle_tool_call(
                        "memory_search", {"query": "matcha oat milk"}
                    )
                )
                self.assertTrue(search_res["success"])
                self.assertGreaterEqual(search_res["count"], 1)

                read_res = json.loads(
                    provider.handle_tool_call(
                        "memory_read", {"topic": "preferences/coffee"}
                    )
                )
                self.assertTrue(read_res["success"])
                self.assertIn("iced matcha", read_res["content"])

                provider.on_session_end(
                    [
                        {
                            "role": "user",
                            "content": "Please remember that my gym locker is 281.",
                        }
                    ]
                )
                provider.shutdown()
            finally:
                for key, old in saved_modules.items():
                    if old is None:
                        sys.modules.pop(key, None)
                    else:
                        sys.modules[key] = old

    def test_loads_through_real_pinned_hermes_memory_manager(self) -> None:
        source = _hermes_source()
        if source is None:
            self.skipTest("Pinned Hermes checkout is not present locally")
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "hermes-home"
            profile.mkdir()
            runtime.install_memory_provider(profile)
            (profile / "config.yaml").write_text(
                json.dumps(
                    {
                        "memory": {
                            "provider": "slate-memory",
                            "memory_enabled": True,
                            "user_profile_enabled": True,
                        }
                    }
                ),
                encoding="utf-8",
            )
            script = """
import json
from agent.memory_manager import MemoryManager
from plugins.memory import load_memory_provider

provider = load_memory_provider("slate-memory")
assert provider is not None, "load_memory_provider returned None"
assert provider.name == "slate-memory"
assert provider.is_available()

mgr = MemoryManager()
mgr.add_provider(provider)
mgr.initialize_all("real-hermes-session")

schemas = [s["name"] for s in mgr.get_all_tool_schemas()]
assert "memory_search" in schemas
assert "memory_read" in schemas
assert "memory_save" in schemas
assert "memory_forget" in schemas

sid = "real-hermes-session"
meta = {"session_id": sid}
mgr.on_memory_write("add", "user", "Prefers oat milk in coffee", metadata=meta)
mgr.sync_all("Please remember my garage code is 7391.", "Got it, 7391.", session_id=sid)
mgr.flush_pending(timeout=5.0)
provider.flush(timeout=5.0)

prompt = mgr.build_system_prompt()
assert "7391" in prompt, prompt
assert "oat milk" in prompt, prompt

prefetched = mgr.prefetch_all("What is my garage code?", session_id=sid)
assert "7391" in prefetched, prefetched

search = json.loads(mgr.handle_tool_call("memory_search", {"query": "garage code"}))
assert search["success"] and search["count"] >= 1

mgr.shutdown_all()
print("REAL_HERMES_OK")
"""
            env = dict(os.environ, HERMES_HOME=str(profile), PYTHONPATH=str(source))
            env.pop("SLATE_MEMORY_DRIVE", None)
            result = subprocess.run(
                [str(source / ".venv/bin/python"), "-c", script],
                cwd=source,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(
                result.returncode,
                0,
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
            )
            self.assertIn("REAL_HERMES_OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
