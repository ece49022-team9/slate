import argparse
import copy
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, FormatChecker

SCHEMA_PATH = Path(__file__).with_name("web_config.schema.json")
DEFAULT_CONFIG_PATH = Path(__file__).with_name("web_config.json")


class WebConfigError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        self.errors = list(errors)
        super().__init__(
            "Invalid Slate web application configuration:\n"
            + "\n".join(f"- {item}" for item in self.errors)
        )


def load_schema(path: Path = SCHEMA_PATH) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(raw)
    return raw


def format_path(parts: Any) -> str:
    tokens = [str(part) for part in parts]
    return ".".join(tokens) if tokens else "root"


def format_error(error: Any) -> str:
    location = format_path(error.absolute_path)
    if error.validator == "required":
        return f"Missing required field at {location}: {error.message}"
    if error.validator == "additionalProperties":
        return f"Unexpected field at {location}: {error.message}"
    return f"Field '{location}': {error.message}"


def check_public_url(url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "Field 'public_url': must be a valid http or https URL with a host"
    try:
        port = parsed.port
    except ValueError:
        return "Field 'public_url': port must be between 1 and 65535"
    if port is not None and not (1 <= port <= 65535):
        return "Field 'public_url': port must be between 1 and 65535"
    return None


def validate_web_config(config: Any, schema_path: Path = SCHEMA_PATH) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise WebConfigError(
            [f"Configuration root must be a JSON object, got {type(config).__name__}"]
        )
    schema = load_schema(schema_path)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    found = sorted(
        validator.iter_errors(config),
        key=lambda err: (
            [str(part) for part in err.absolute_path],
            err.validator,
            err.message,
        ),
    )
    errors = [format_error(err) for err in found]
    public_url = config.get("public_url")
    if isinstance(public_url, str) and not any(
        "Field 'public_url':" in item for item in errors
    ):
        url_error = check_public_url(public_url)
        if url_error is not None:
            errors.append(url_error)
    if errors:
        raise WebConfigError(errors)
    return copy.deepcopy(config)


def validate_web_config_file(
    path: Path, schema_path: Path = SCHEMA_PATH
) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise WebConfigError(
            [f"Could not read configuration file '{path}': {error}"]
        ) from error
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as error:
        raise WebConfigError(
            [f"Configuration file '{path}' is not valid JSON: {error}"]
        ) from error
    return validate_web_config(parsed, schema_path=schema_path)


def load_runtime_web_config(
    env: Mapping[str, str] | None = None,
    schema_path: Path = SCHEMA_PATH,
    default_path: Path = DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    source = os.environ if env is None else env
    configured = source.get("SLATE_WEB_CONFIG", "").strip()
    path = Path(configured) if configured else default_path
    config = validate_web_config_file(path, schema_path=schema_path)
    merged = copy.deepcopy(config)
    public_url = source.get("SLATE_PUBLIC_URL", "").strip()
    if public_url:
        merged["public_url"] = public_url.rstrip("/")
    web_dir = source.get("SLATE_WEB", "").strip()
    if web_dir:
        merged["web_dir"] = web_dir
    environment = source.get("SLATE_ENV", "").strip()
    if environment:
        merged["environment"] = environment
    return validate_web_config(merged, schema_path=schema_path)


def run_self_test() -> int:
    valid = validate_web_config_file(DEFAULT_CONFIG_PATH)
    print(
        f"PASS valid config: {DEFAULT_CONFIG_PATH.name} "
        f"(schema_version={valid['schema_version']}, env={valid['environment']}, "
        f"recent_history_limit={valid['tasks']['recent_history_limit']})"
    )
    missing = copy.deepcopy(valid)
    del missing["public_url"]
    bad_enum = copy.deepcopy(valid)
    bad_enum["environment"] = "invalid-env"
    bad_bound = copy.deepcopy(valid)
    bad_bound["tasks"]["recent_history_limit"] = 0
    bad_extra = copy.deepcopy(valid)
    bad_extra["unknown_flag"] = True
    cases = [
        ("missing required field public_url", missing),
        ("invalid environment enum", bad_enum),
        ("out-of-bounds tasks.recent_history_limit", bad_bound),
        ("unexpected extra field unknown_flag", bad_extra),
    ]
    for label, sample in cases:
        try:
            validate_web_config(sample)
        except WebConfigError as error:
            print(f"REJECTED {label}: {error.errors[0]}")
        else:
            print(f"ERROR expected rejection for {label}", file=sys.stderr)
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m slate.web_config",
        description=(
            "Validate Slate web application configuration against its "
            "version-controlled JSON schema."
        ),
    )
    parser.add_argument(
        "config",
        nargs="?",
        help=(
            "Path to a JSON configuration file "
            "(defaults to server/slate/web_config.json)."
        ),
    )
    parser.add_argument(
        "--schema",
        default=str(SCHEMA_PATH),
        help="Path to the JSON schema file.",
    )
    parser.add_argument(
        "--json",
        dest="inline_json",
        help="Validate an inline JSON string instead of a file.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Demonstrate valid configuration pass and schema violation rejections.",
    )
    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_test()
    schema_path = Path(args.schema)
    try:
        if args.inline_json is not None:
            try:
                parsed = json.loads(args.inline_json)
            except json.JSONDecodeError as error:
                raise WebConfigError(
                    [f"Inline JSON is not valid JSON: {error}"]
                ) from error
            validated = validate_web_config(parsed, schema_path=schema_path)
            source_label = "<inline>"
        elif args.config:
            path = Path(args.config)
            validated = validate_web_config_file(path, schema_path=schema_path)
            source_label = str(path)
        else:
            validated = load_runtime_web_config(schema_path=schema_path)
            source_label = str(DEFAULT_CONFIG_PATH)
    except WebConfigError as error:
        print(str(error), file=sys.stderr)
        return 1
    print(
        f"slate.web_config ok: {source_label} "
        f"(schema={validated['schema_version']}, env={validated['environment']}, "
        f"api={validated['api_base_path']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
