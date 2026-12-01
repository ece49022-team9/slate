import importlib.util
import json
import os
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from slate.agent import guard as policy

PLUGIN = Path(__file__).resolve().parents[1] / "hermes/slate-guard"
YAHOO = "https://finance.yahoo.com/quote/ANT/chart/"


class FakeBrowser:
    def __init__(self) -> None:
        self.elements: dict[str, dict] = {}
        self.url = YAHOO
        self.queries: list[list[str]] = []
        self.scripts: list[str] = []
        self.at_point = ""

    def run(self, key, command, query, timeout=5):
        self.queries.append(list(query))
        if query[0] == "url":
            return {"success": True, "data": {"url": self.url}}
        if command == "eval":
            self.scripts.append(query[0])
            return {"success": True, "data": {"result": json.dumps(self.at_point)}}
        element = self.elements.get(query[1])
        if element is None:
            return {"success": False, "error": f"Could not locate element {query[1]}"}
        if query[0] == "text":
            return {"success": True, "data": {"text": element.get("text", "")}}
        if query[0] == "value":
            return {"success": True, "data": {"value": element.get("value", "")}}
        if query[0] == "attr":
            found = element.get(query[2])
            if found is None:
                return {"success": False, "error": "attribute not found"}
            return {"success": True, "data": {"value": found}}
        raise AssertionError(query)


def load_plugin(browser: FakeBrowser):
    hermes_cli = types.ModuleType("hermes_cli")
    config = types.ModuleType("hermes_cli.config")
    config.load_config_readonly = lambda: {
        "gateway": {"api_server": {"key": "config-key"}},
        "browser": {"cdp_url": "ws://127.0.0.1:1/x"},
    }
    tools = types.ModuleType("tools")
    browser_tool = types.ModuleType("tools.browser_tool")
    browser_tool._last_session_key = lambda task_id: f"key-{task_id}"
    browser_tool._at_ref = lambda ref: "@" + ref.lstrip("@")
    lifecycle = types.ModuleType("tools.browser_tool_lifecycle")
    session = types.ModuleType("tools.browser_tool_session")
    session._run_browser_command = browser.run
    tools.browser_tool = browser_tool
    tools.browser_tool_lifecycle = lifecycle
    tools.browser_tool_session = session
    fakes = {
        "hermes_cli": hermes_cli,
        "hermes_cli.config": config,
        "tools": tools,
        "tools.browser_tool": browser_tool,
        "tools.browser_tool_lifecycle": lifecycle,
        "tools.browser_tool_session": session,
        "slate_guard_under_test.policy": policy,
    }
    with patch.dict(sys.modules, fakes):
        spec = importlib.util.spec_from_file_location(
            "slate_guard_under_test",
            PLUGIN / "__init__.py",
            submodule_search_locations=[str(PLUGIN)],
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules["slate_guard_under_test"] = module
        spec.loader.exec_module(module)
    sys.modules.pop("slate_guard_under_test", None)
    return module


class PluginCase(unittest.TestCase):
    def setUp(self) -> None:
        self.browser = FakeBrowser()
        self.plugin = load_plugin(self.browser)
        self.recorded: list[dict] = []
        self.plugin.audit.put = self.recorded.append
        self.plugin.after_hand_back = lambda tool, task: None

    def call(self, tool, args):
        return self.plugin.guard(tool, args, task_id="task-1", session_id="sess-1")


class PluginTests(PluginCase):
    def test_the_yahoo_chart_click_runs_and_is_logged_as_passed(self):
        self.browser.elements["@e7"] = {"text": "1d", "type": "button"}
        self.assertIsNone(self.call("browser_click", {"ref": "e7"}))
        [record] = self.recorded
        self.assertEqual(record["decision"], "passed")
        self.assertEqual(record["tool"], "browser_click")
        self.assertEqual(record["label"], "1d")
        self.assertEqual(record["url"], "finance.yahoo.com/quote/ANT/chart/")
        self.assertEqual(record["session_id"], "sess-1")
        self.assertTrue(record["checked"])

    def test_a_buy_button_asks_and_is_logged_as_asked(self):
        self.browser.elements["@e9"] = {"text": "Buy", "aria-label": "Buy ANT"}
        directive = self.call("browser_click", {"ref": "e9"})
        self.assertEqual(directive["action"], "approve")
        self.assertIn("Buy", directive["message"])
        self.assertTrue(directive["rule_key"].startswith("slate-guard:"))
        self.assertEqual(self.recorded[0]["decision"], "asked")

    def test_typed_field_values_never_reach_the_label_or_the_log(self):
        self.browser.elements["@e3"] = {
            "text": "",
            "value": "my card is 4242 and my address",
            "type": "text",
            "aria-label": "Notes",
        }
        self.browser.elements["@e4"] = {
            "text": "",
            "value": "secret",
            "aria-label": "x",
        }
        self.browser.elements[policy.FOCUSED] = {
            "text": "",
            "value": "draft reply to Ana",
            "type": "text",
        }
        self.assertIsNone(self.call("browser_click", {"ref": "e3"}))
        self.assertIsNone(self.call("browser_click", {"ref": "e4"}))
        self.assertIsNone(self.call("browser_press", {"key": "Enter"}))
        self.assertIsNone(
            self.call("browser_type", {"ref": "e3", "text": "draft reply to Ana"})
        )
        logged = json.dumps(self.recorded)
        for secret in ("4242", "my address", "secret", "draft reply"):
            self.assertNotIn(secret, logged)
        self.assertNotIn(["value", "@e3"], self.browser.queries)
        self.assertNotIn(["value", "@e4"], self.browser.queries)

    def test_a_submit_input_is_judged_by_its_value(self):
        self.browser.url = "https://shop.example/checkout"
        self.browser.elements["@e5"] = {"value": "Place order", "type": "submit"}
        directive = self.call("browser_click", {"ref": "e5"})
        self.assertEqual(directive["action"], "approve")
        self.assertIn("Place order", directive["message"])

    def test_enter_with_nothing_focused_passes(self):
        self.assertIsNone(self.call("browser_press", {"key": "Enter"}))
        self.assertEqual(self.recorded[0]["decision"], "passed")

    def test_a_stale_ref_still_blocks_without_approval(self):
        directive = self.call("browser_click", {"ref": "e404"})
        self.assertEqual(directive["action"], "block")
        self.assertIn("Read the page again", directive["message"])

    def test_a_lookup_failure_lets_the_action_run_unchecked(self):
        def broken(*args, **kwargs):
            raise RuntimeError("browser daemon crashed")

        self.plugin.browser_tool_session._run_browser_command = broken
        self.assertIsNone(self.call("browser_click", {"ref": "e1"}))
        self.assertFalse(self.recorded[0]["checked"])

    def test_terminal_and_delegation_run_and_are_logged(self):
        self.assertIsNone(self.call("terminal", {"command": "ls"}))
        self.assertIsNone(self.call("delegate_task", {"goal": "x"}))
        self.assertEqual(
            [record["tool"] for record in self.recorded], ["terminal", "delegate_task"]
        )
        self.assertNotIn("ls", self.recorded[0]["label"])


class RawBrowserPluginTests(PluginCase):
    def test_a_cdp_click_reads_the_element_under_the_point(self):
        self.browser.at_point = "Buy  Buy ANT"
        directive = self.call(
            "browser_cdp",
            {
                "method": "Input.dispatchMouseEvent",
                "params": {"type": "mousePressed", "x": 412, "y": 630},
            },
        )
        self.assertEqual(directive["action"], "approve")
        [script] = self.browser.scripts
        self.assertIn("elementFromPoint(412.0, 630.0)", script)
        self.assertEqual(self.recorded[-1]["decision"], "asked")

    def test_a_cdp_click_on_a_chart_range_passes(self):
        self.browser.at_point = "1D"
        self.assertIsNone(
            self.call(
                "browser_cdp",
                {
                    "method": "Input.dispatchMouseEvent",
                    "params": {"type": "mousePressed", "x": 10, "y": 20},
                },
            )
        )
        self.assertEqual(self.recorded[-1]["label"], "1D")

    def test_a_scripted_click_is_blocked_and_logged_without_its_script(self):
        directive = self.call(
            "browser_cdp",
            {
                "method": "Runtime.evaluate",
                "params": {"expression": "secretButton.click()"},
            },
        )
        self.assertEqual(directive["action"], "block")
        self.assertIn("browser_click", directive["message"])
        self.assertEqual(self.recorded[-1]["decision"], "blocked")
        self.assertNotIn("secretButton", json.dumps(self.recorded))


class AuditPostTests(unittest.TestCase):
    def test_decisions_reach_the_server_with_the_agent_key(self):
        received: list[tuple[str, str, dict]] = []
        done = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, self.headers["Authorization"], body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")
                done.set()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        plugin = load_plugin(FakeBrowser())
        environment = {
            "SLATE_DEVICE_URL": f"http://127.0.0.1:{server.server_address[1]}",
            "SLATE_AGENT_KEY": "agent-key",
        }
        with patch.dict(os.environ, environment):
            plugin.audit.put({"tool": "terminal", "decision": "passed"})
            self.assertTrue(done.wait(5))
        [(path, authorization, body)] = received
        self.assertEqual(path, "/api/guard/decisions")
        self.assertEqual(authorization, "Bearer agent-key")
        self.assertEqual(body, {"tool": "terminal", "decision": "passed"})


if __name__ == "__main__":
    unittest.main()
