import json
import unittest
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.screen.cards import verdict
from slate.visuals import cards as compose
from slate.visuals.market import Instrument, Series, yahoo_series
from slate.visuals.sports import BY_KEY, scoreboard_from, standings_from

MARKET = Path(__file__).parent / "fixtures/visuals/market"
SPORTS = Path(__file__).parent / "fixtures/visuals/sports"
APPLE = Instrument("AAPL", "Apple Inc.", "stock")


def record(folder: Path, name: str) -> dict:
    return json.loads((folder / name).read_text())


def message(card: dict) -> dict:
    return {"type": "card", "turn_id": "t", **card}


PRICES = st.floats(0.0001, 1e6, allow_nan=False, allow_infinity=False)


@st.composite
def series(draw) -> Series:
    span = draw(st.sampled_from(list(compose.SPAN_WORDS)))
    values = draw(st.lists(PRICES, min_size=2, max_size=400))
    start = 1_796_000_000
    points = [(start + 300 * i, value) for i, value in enumerate(values)]
    kind = draw(st.sampled_from(["stock", "index", "crypto", "etf"]))
    reference = draw(PRICES)
    change = (values[-1] - reference) / reference * 100
    return Series(
        symbol="TEST",
        name=draw(st.text(min_size=1, max_size=60)),
        currency=draw(st.sampled_from(["USD", "EUR", ""])),
        kind=kind,
        span=span,
        points=points,
        last=values[-1],
        reference=reference,
        change=values[-1] - reference,
        change_percent=change,
        as_of=points[-1][0],
        source="Yahoo Finance",
    )


class TickTests(unittest.TestCase):
    @settings(deadline=None)
    @given(PRICES, PRICES)
    def test_ticks_stay_inside_short_and_spaced(self, a, b):
        lo, hi = compose.bounds([a, b])
        found = compose.ticks(lo, hi)
        self.assertLessEqual(len(found), 4)
        ats = [tick["at"] for tick in found]
        self.assertEqual(ats, sorted(set(ats)))
        for tick in found:
            self.assertTrue(60 <= tick["at"] <= 960)
            self.assertLessEqual(len(tick["text"]), 8)
        for first, second in zip(ats, ats[1:], strict=False):
            self.assertGreaterEqual(second - first, 150)

    def test_a_narrow_week_still_gets_two_labels(self):
        self.assertEqual(
            [t["text"] for t in compose.ticks(344.9, 360.1)], ["350", "355"]
        )


class ChartTests(unittest.TestCase):
    @settings(max_examples=200, deadline=None)
    @given(series())
    def test_any_fetched_series_makes_a_card_the_board_accepts(self, fetched):
        card = compose.stock_chart(fetched)
        self.assertEqual(verdict(message(card)), "show")
        tile = compose.stock_stat(fetched)
        self.assertEqual(verdict(message(tile)), "show")

    @settings(max_examples=100, deadline=None)
    @given(series())
    def test_the_line_keeps_the_order_of_the_fetched_prices(self, fetched):
        card = compose.stock_chart(fetched)
        drawn = card["data"]["series"][0]["points"]
        prices = [v for _, v in compose.thin(fetched.points, 120)]
        self.assertEqual(len(drawn), len(prices))
        for (a, b), (p, q) in zip(
            zip(prices, prices[1:], strict=False),
            zip(drawn, drawn[1:], strict=False),
            strict=True,
        ):
            if a < b:
                self.assertLessEqual(p, q)
            elif a > b:
                self.assertGreaterEqual(p, q)

    def test_a_recorded_week_shows_its_last_price_change_and_source(self):
        fetched = yahoo_series(record(MARKET, "yahoo-aapl-week.json"), APPLE, "week", 0)
        data = compose.stock_chart(fetched)["data"]
        self.assertEqual(data["value"], compose.price(fetched.last, "USD", "stock"))
        self.assertEqual(data["change"], compose.percent(fetched.change_percent))
        self.assertTrue(data["source"].startswith("Yahoo Finance, "))
        self.assertEqual(data["style"], "area")
        self.assertGreaterEqual(len(data["y"]), 1)

    def test_a_bar_chart_refuses_more_than_24_bars(self):
        with self.assertRaises(ValueError):
            compose.plain_chart("x", [1.0] * 25, [], "bar", "user")

    def test_names_are_folded_to_ascii(self):
        self.assertEqual(compose.clip("Fernández 48'", 20), "Fernandez 48'")


class SportsCardTests(unittest.TestCase):
    def test_every_recorded_match_makes_a_scoreboard_the_board_accepts(self):
        for name, league in (
            ("espn-eng1-scoreboard-20261129.json", "eng.1"),
            ("espn-esp1-scoreboard-20261122.json", "esp.1"),
            ("espn-nba-scoreboard-20261130.json", "nba"),
        ):
            matches = scoreboard_from(record(SPORTS, name), BY_KEY[league], 0)
            self.assertTrue(matches)
            for match in matches:
                card = compose.score_card(match)
                self.assertEqual(verdict(message(card)), "show", match.id)
                data = card["data"]
                if match.state != "pre":
                    self.assertEqual(data["home"].get("score"), match.home.score)
                    self.assertEqual(data["away"].get("score"), match.away.score)
            table = compose.scores_table(matches)
            self.assertEqual(verdict(message(table)), "show")

    def test_standings_center_on_the_asked_team(self):
        table = standings_from(
            record(SPORTS, "espn-eng1-standings.json"), BY_KEY["eng.1"], {}
        )
        for row in table.rows:
            card = compose.standings_table(table, row.team)
            self.assertEqual(verdict(message(card)), "show")
            marked = [r for r in card["data"]["rows"] if r.get("mark")]
            self.assertEqual(len(marked), 1)
            self.assertIn(row.team[:10], marked[0]["cells"][0])


if __name__ == "__main__":
    unittest.main()
