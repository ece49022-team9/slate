import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from slate.screen.cards import verdict
from slate.screen.fixtures import BASE
from slate.screen.host import Host
from slate.screen.screens import render

sys.path.insert(0, str(Path(__file__).parent))
from test_tft_screen import cards, differ  # noqa: E402

VECTORS = json.loads((Path(__file__).parent / "vectors/display_cards.json").read_text())
HOST: Host | None = None
JSON_VALUES = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(-(2**40), 2**40),
        st.floats(allow_nan=False, allow_infinity=False),
        st.text(max_size=40),
    ),
    lambda inner: st.one_of(
        st.lists(inner, max_size=5),
        st.dictionaries(st.text(max_size=8), inner, max_size=5),
    ),
    max_leaves=12,
)


def setUpModule() -> None:
    global HOST
    HOST = Host()


def tearDownModule() -> None:
    if HOST:
        HOST.close()


def running(card: dict) -> int:
    if card["kind"] != "task":
        return 0
    steps = card.get("steps", [])
    return 0 if steps and all(step["state"] == "done" for step in steps) else 1


def message(card: dict) -> dict:
    data = {
        key: value for key, value in card.items() if key not in ("kind", "remaining_s")
    }
    if card["kind"] == "confirm":
        data["expires_in_s"] = card["expires_in_s"]
    return {"type": "card", "turn_id": "t1", "kind": card["kind"], "data": data}


@st.composite
def mutated(draw) -> dict:
    base = message(draw(cards()))
    path = draw(st.sampled_from(["data", "top", "item"]))
    value = draw(JSON_VALUES)
    if path == "top":
        base[draw(st.sampled_from(["kind", "ttl_s", "data"]))] = value
    elif path == "data":
        keys = list(base["data"]) or ["value"]
        base["data"][draw(st.sampled_from(keys))] = value
    else:
        lists = [
            key
            for key, entry in base["data"].items()
            if isinstance(entry, list) and entry
        ]
        if lists:
            entries = base["data"][draw(st.sampled_from(lists))]
            entry = entries[draw(st.integers(0, len(entries) - 1))]
            entry[draw(st.sampled_from(list(entry) or ["x"]))] = value
    return base


class VectorTests(unittest.TestCase):
    def test_python_validator_follows_every_vector(self):
        for vector in VECTORS:
            self.assertEqual(
                verdict(vector["message"]), vector["verdict"], vector["name"]
            )

    def test_device_parser_follows_every_vector(self):
        renderer = HOST.renderer()
        try:
            for vector in VECTORS:
                got, why = renderer.parse(vector["message"])
                self.assertEqual(got, vector["verdict"], f"{vector['name']}: {why}")
        finally:
            renderer.close()


class ParserTests(unittest.TestCase):
    def setUp(self):
        self.renderer = HOST.renderer()

    def tearDown(self):
        self.renderer.close()

    @settings(
        max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(cards())
    def test_every_card_within_limits_parses_and_draws_like_the_reference(self, card):
        sent = message(card)
        self.assertEqual(verdict(sent), "show")
        scene = replace(BASE, content="card", card=card, tasks=running(card))
        self.renderer.set(replace(scene, content="", card=None))
        if card["kind"] == "confirm":
            card = dict(card, remaining_s=card["expires_in_s"])
            scene = replace(scene, card=card)
        got, why = self.renderer.parse(sent)
        self.assertEqual(got, "show", why)
        frame = self.renderer.render(scene.frame, full=True)
        self.assertEqual(differ(frame.pixels, render(scene).pixels()), "")

    @settings(
        max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(mutated())
    def test_device_and_server_agree_on_any_message(self, sent):
        got, why = self.renderer.parse(sent)
        self.assertEqual(got, verdict(sent), why)


if __name__ == "__main__":
    unittest.main()
