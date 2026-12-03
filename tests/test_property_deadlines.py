import ast
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def named(decorator: ast.expr) -> str:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    return target.id if isinstance(target, ast.Name) else ""


def without_deadline_off(path: Path) -> list[str]:
    missing = []
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        names = [named(decorator) for decorator in node.decorator_list]
        if "given" not in names:
            continue
        deadline_off = any(
            isinstance(decorator, ast.Call)
            and named(decorator) == "settings"
            and any(
                keyword.arg == "deadline"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is None
                for keyword in decorator.keywords
            )
            for decorator in node.decorator_list
        )
        if not deadline_off:
            missing.append(f"{path.name}:{node.lineno} {node.name}")
    return missing


class PropertyDeadlineTests(unittest.TestCase):
    def test_every_property_test_turns_the_wall_clock_deadline_off(self):
        missing = [
            entry
            for path in sorted(TESTS.glob("test_*.py"))
            for entry in without_deadline_off(path)
        ]
        self.assertEqual(missing, [])

    def test_a_property_test_on_the_default_deadline_is_found(self):
        sample = TESTS.parent / ".local" / "deadline_sample.py"
        sample.parent.mkdir(exist_ok=True)
        sample.write_text(
            "from hypothesis import given, settings, strategies as st\n"
            "@given(st.integers())\n"
            "def test_a(x): pass\n"
            "@settings(max_examples=5)\n"
            "@given(st.integers())\n"
            "def test_b(x): pass\n"
            "@settings(deadline=None)\n"
            "@given(st.integers())\n"
            "def test_c(x): pass\n"
        )
        try:
            self.assertEqual(
                without_deadline_off(sample),
                ["deadline_sample.py:3 test_a", "deadline_sample.py:6 test_b"],
            )
        finally:
            sample.unlink()
