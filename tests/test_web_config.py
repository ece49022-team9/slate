import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from slate.app import app
from slate.web_config import (
    DEFAULT_CONFIG_PATH,
    SCHEMA_PATH,
    WebConfigError,
    load_runtime_web_config,
    load_schema,
    main,
    validate_web_config,
    validate_web_config_file,
)


def baseline() -> dict:
    return validate_web_config_file(DEFAULT_CONFIG_PATH)


class WebConfigValidatorTests(unittest.TestCase):
    def test_schema_and_default_config_are_valid(self):
        schema = load_schema(SCHEMA_PATH)
        self.assertEqual(schema["type"], "object")
        config = validate_web_config_file(DEFAULT_CONFIG_PATH)
        self.assertEqual(config["schema_version"], "1.0")
        self.assertEqual(config["tasks"]["recent_history_limit"], 5)
        self.assertEqual(
            config["tasks"]["allowed_states"],
            ["pending", "successful", "failed", "unverified"],
        )

    def test_rejects_every_missing_top_level_required_field(self):
        schema = load_schema(SCHEMA_PATH)
        for field in schema["required"]:
            with self.subTest(missing=field):
                broken = baseline()
                del broken[field]
                with self.assertRaises(WebConfigError) as ctx:
                    validate_web_config(broken)
                self.assertIn(field, str(ctx.exception))

    def test_rejects_every_missing_nested_required_field(self):
        schema = load_schema(SCHEMA_PATH)
        for section in ("session", "events", "tasks", "perf_budget"):
            for field in schema["properties"][section]["required"]:
                with self.subTest(section=section, missing=field):
                    broken = baseline()
                    del broken[section][field]
                    with self.assertRaises(WebConfigError) as ctx:
                        validate_web_config(broken)
                    self.assertIn(field, str(ctx.exception))

    def test_rejects_type_enum_bounds_format_and_extra_field_violations(self):
        cases = [
            ("wrong_version", lambda c: c.__setitem__("schema_version", "2.0")),
            ("empty_app_name", lambda c: c.__setitem__("app_name", "")),
            ("bad_environment", lambda c: c.__setitem__("environment", "qa")),
            ("bad_api_base", lambda c: c.__setitem__("api_base_path", "api/v1")),
            (
                "bad_url_scheme",
                lambda c: c.__setitem__("public_url", "ftp://slate.local"),
            ),
            (
                "bad_url_port",
                lambda c: c.__setitem__("public_url", "https://slate.local:70000"),
            ),
            (
                "bool_as_integer",
                lambda c: c["tasks"].__setitem__("recent_history_limit", True),
            ),
            (
                "history_limit_zero",
                lambda c: c["tasks"].__setitem__("recent_history_limit", 0),
            ),
            (
                "history_limit_too_large",
                lambda c: c["tasks"].__setitem__("recent_history_limit", 99),
            ),
            (
                "duplicate_task_state",
                lambda c: c["tasks"].__setitem__(
                    "allowed_states", ["pending", "pending", "failed", "unverified"]
                ),
            ),
            (
                "unknown_task_state",
                lambda c: c["tasks"].__setitem__(
                    "allowed_states", ["pending", "done", "failed", "unverified"]
                ),
            ),
            (
                "bad_same_site",
                lambda c: c["session"].__setitem__("same_site", "none"),
            ),
            (
                "low_session_age",
                lambda c: c["session"].__setitem__("max_age_seconds", 5),
            ),
            (
                "zero_ping_interval",
                lambda c: c["events"].__setitem__("ping_interval_seconds", 0),
            ),
            (
                "low_reconnect_max",
                lambda c: c["events"].__setitem__("reconnect_max_ms", 100),
            ),
            (
                "perf_budget_too_small",
                lambda c: c["perf_budget"].__setitem__("entry_js_raw_bytes", 10),
            ),
            ("extra_top_level", lambda c: c.__setitem__("extra_key", 1)),
            ("extra_nested", lambda c: c["session"].__setitem__("extra_key", 1)),
        ]
        for label, mutate in cases:
            with self.subTest(case=label):
                broken = copy.deepcopy(baseline())
                mutate(broken)
                with self.assertRaises(WebConfigError) as ctx:
                    validate_web_config(broken)
                self.assertGreater(len(ctx.exception.errors), 0)

    def test_rejects_non_object_and_malformed_json_file(self):
        with self.assertRaises(WebConfigError):
            validate_web_config(["not", "an", "object"])
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "broken.json"
            bad.write_text("{not json", encoding="utf-8")
            with self.assertRaises(WebConfigError) as ctx:
                validate_web_config_file(bad)
            self.assertIn("not valid JSON", str(ctx.exception))

    def test_runtime_config_env_overrides_and_rejection(self):
        loaded = load_runtime_web_config(
            {
                "SLATE_PUBLIC_URL": "https://slate.example.com/",
                "SLATE_WEB": "/opt/slate/web",
                "SLATE_ENV": "staging",
            }
        )
        self.assertEqual(loaded["public_url"], "https://slate.example.com")
        self.assertEqual(loaded["web_dir"], "/opt/slate/web")
        self.assertEqual(loaded["environment"], "staging")

        with self.assertRaises(WebConfigError):
            load_runtime_web_config({"SLATE_PUBLIC_URL": "not-a-url"})
        with self.assertRaises(WebConfigError):
            load_runtime_web_config({"SLATE_ENV": "unknown"})

        with tempfile.TemporaryDirectory() as tmp:
            bad_file = Path(tmp) / "bad_web_config.json"
            broken = baseline()
            del broken["session"]
            bad_file.write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaises(WebConfigError) as ctx:
                load_runtime_web_config({"SLATE_WEB_CONFIG": str(bad_file)})
            self.assertIn("session", str(ctx.exception))

    def test_app_lifespan_loads_validated_web_config(self):
        with (
            patch("slate.voice.session.speech_backends", return_value={}),
            patch.dict(
                os.environ,
                {"SLATE_DEVICES": "memory", "SLATE_PUBLIC_URL": ""},
            ),
            TestClient(app, base_url="https://slate.test") as client,
        ):
            self.assertEqual(client.app.state.web_config["app_name"], "Slate")
            self.assertEqual(
                client.app.state.web_config["tasks"]["recent_history_limit"], 5
            )

    def test_cli_pass_fail_and_self_test(self):
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([])
        self.assertEqual(code, 0)
        self.assertIn("slate.web_config ok", out.getvalue())

        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--json", json.dumps({"app_name": "Slate"})])
        self.assertEqual(code, 1)
        self.assertIn("Missing required field", err.getvalue())

        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--self-test"])
        self.assertEqual(code, 0)
        self.assertIn("PASS valid config", out.getvalue())
        self.assertIn("REJECTED missing required field", out.getvalue())
