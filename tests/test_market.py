import asyncio
import json
import math
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from hypothesis import given, settings
from hypothesis import strategies as st
from slate.visuals.market import (
    KNOWN,
    MAX_POINTS,
    Instrument,
    Market,
    MarketError,
    Series,
    Unavailable,
    aliased,
    choose_coin,
    choose_nasdaq,
    choose_yahoo,
    cnbc_series,
    coingecko_series,
    finished,
    for_agent,
    nasdaq_history,
    nasdaq_intraday,
    thin,
    tidy,
    yahoo_series,
)

FIXTURES = Path(__file__).parent / "fixtures/visuals/market"
EASTERN = ZoneInfo("America/New_York")
APPLE = Instrument(
    "AAPL", "Apple Inc.", "stock", nasdaq=("AAPL", "stocks"), cnbc="AAPL"
)


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def meta(name: str) -> dict:
    return fixture(name)["chart"]["result"][0]["meta"]


def open_time(name: str) -> float:
    return meta(name)["currentTradingPeriod"]["regular"]["start"] + 600


def eastern(at: float) -> datetime:
    return datetime.fromtimestamp(at, EASTERN)


def assert_chart(case: unittest.TestCase, series: Series) -> None:
    times = [at for at, _ in series.points]
    case.assertGreaterEqual(len(series.points), 2)
    case.assertLessEqual(len(series.points), MAX_POINTS)
    case.assertEqual(times, sorted(set(times)))
    case.assertTrue(all(math.isfinite(price) for _, price in series.points))
    case.assertAlmostEqual(series.change, series.last - series.reference)
    case.assertAlmostEqual(
        series.change_percent, series.change / series.reference * 100
    )


class YahooParsingTests(unittest.TestCase):
    def test_apple_today_measures_from_the_previous_close(self):
        data = fixture("yahoo-aapl-day.json")
        series = yahoo_series(data, APPLE, "day", open_time("yahoo-aapl-day.json"))
        assert_chart(self, series)
        result = data["chart"]["result"][0]
        self.assertEqual(
            series.points[0],
            (result["timestamp"][0], result["indicators"]["quote"][0]["close"][0]),
        )
        self.assertEqual(series.last, result["meta"]["regularMarketPrice"])
        self.assertEqual(series.reference, result["meta"]["previousClose"])
        self.assertEqual(series.as_of, result["meta"]["regularMarketTime"])
        self.assertEqual(series.market_state, "open")
        self.assertEqual(series.exchange_tz, "America/New_York")
        self.assertEqual(series.source, "Yahoo Finance")
        self.assertEqual((series.kind, series.currency), ("stock", "USD"))

    def test_apple_week_and_year_measure_from_their_first_point(self):
        for name, span, count in (
            ("yahoo-aapl-week.json", "week", 59),
            ("yahoo-aapl-year.json", "year", 252),
        ):
            series = yahoo_series(fixture(name), APPLE, span, open_time(name))
            assert_chart(self, series)
            self.assertEqual(len(series.points), count)
            self.assertEqual(series.reference, series.points[0][1])
            self.assertEqual(series.span, span)

    def test_the_market_state_follows_the_trading_periods(self):
        data = fixture("yahoo-aapl-day.json")
        periods = meta("yahoo-aapl-day.json")["currentTradingPeriod"]
        for at, state in (
            (periods["pre"]["start"] + 1, "pre"),
            (periods["regular"]["start"] + 1, "open"),
            (periods["post"]["start"] + 1, "post"),
            (periods["post"]["end"] + 1, "closed"),
        ):
            self.assertEqual(yahoo_series(data, APPLE, "day", at).market_state, state)

    def test_the_s_and_p_is_an_index_with_its_own_name(self):
        series = yahoo_series(
            fixture("yahoo-gspc-day.json"),
            KNOWN["^GSPC"],
            "day",
            open_time("yahoo-gspc-day.json"),
        )
        assert_chart(self, series)
        self.assertEqual(
            (series.symbol, series.name, series.kind), ("^GSPC", "S&P 500", "index")
        )
        self.assertEqual(series.reference, 7344.73)

    def test_bitcoin_trades_around_the_clock_in_utc(self):
        series = yahoo_series(
            fixture("yahoo-btc-usd-week.json"), KNOWN["BTC-USD"], "week", 0
        )
        assert_chart(self, series)
        self.assertEqual(len(series.points), 233)
        self.assertEqual(
            (series.kind, series.market_state, series.exchange_tz),
            ("crypto", "open", "UTC"),
        )

    def test_a_missing_symbol_or_empty_chart_is_unavailable(self):
        with self.assertRaises(Unavailable):
            yahoo_series(fixture("yahoo-missing.json"), APPLE, "day", 0)
        data = fixture("yahoo-aapl-day.json")
        data["chart"]["result"][0]["timestamp"] = []
        with self.assertRaises(Unavailable):
            yahoo_series(data, APPLE, "day", 0)


class NasdaqParsingTests(unittest.TestCase):
    def test_intraday_keeps_the_regular_session_in_eastern_time(self):
        chart = fixture("nasdaq-aapl-chart.json")
        series = nasdaq_intraday(chart, fixture("nasdaq-aapl-info.json"), APPLE)
        assert_chart(self, series)
        first, last = eastern(series.points[0][0]), eastern(series.points[-1][0])
        self.assertEqual((first.hour, first.minute), (9, 30))
        self.assertEqual((last.hour, last.minute), (14, 31))
        self.assertEqual(series.reference, 354.0)
        self.assertEqual(series.last, 350.8103)
        self.assertEqual(eastern(series.as_of).strftime("%H:%M"), "14:32")
        self.assertEqual(series.market_state, "open")
        self.assertEqual(series.source, "Nasdaq")
        raw = {row["x"]: row["y"] for row in chart["data"]["chart"]}
        self.assertTrue(all(price in raw.values() for _, price in series.points))

    def test_history_adds_the_live_quote_after_the_last_close(self):
        info = fixture("nasdaq-aapl-info.json")
        week = nasdaq_history(
            fixture("nasdaq-aapl-historical-week.json"), info, APPLE, "week"
        )
        assert_chart(self, week)
        self.assertEqual(
            [price for _, price in week.points], [354.07, 355.58, 358.54, 354.0, 350.9]
        )
        self.assertEqual(
            eastern(week.points[0][0]).strftime("%Y-%m-%d %H:%M"), "2026-11-24 16:00"
        )
        self.assertEqual(week.reference, 354.07)
        year = nasdaq_history(
            fixture("nasdaq-aapl-historical-year.json"), info, APPLE, "year"
        )
        assert_chart(self, year)
        self.assertEqual(len(year.points), 252)
        self.assertEqual(year.reference, 283.1)
        self.assertEqual(year.last, 350.9)

    def test_an_index_nasdaq_carries_is_charted(self):
        series = nasdaq_intraday(
            fixture("nasdaq-comp-chart.json"),
            fixture("nasdaq-comp-info.json"),
            KNOWN["^IXIC"],
        )
        assert_chart(self, series)
        self.assertEqual(series.reference, 24479.21)
        self.assertEqual(series.last, 24797.95)
        self.assertEqual(series.name, "Nasdaq Composite")

    def test_an_index_nasdaq_lacks_is_unavailable(self):
        with self.assertRaises(Unavailable) as caught:
            nasdaq_intraday(fixture("nasdaq-spx-info.json"), None, KNOWN["^GSPC"])
        self.assertFalse(caught.exception.down)


class OtherSourceTests(unittest.TestCase):
    def test_cnbc_keeps_only_the_latest_session_for_a_day(self):
        series = cnbc_series(
            fixture("cnbc-spx-1d.json"),
            fixture("cnbc-spx-quote.json"),
            KNOWN["^GSPC"],
            "day",
            1796152500,
        )
        assert_chart(self, series)
        days = {eastern(at).date().isoformat() for at, _ in series.points}
        self.assertEqual(days, {"2026-12-01"})
        self.assertEqual(series.reference, 7344.73)
        self.assertEqual(series.last, 7404.27)
        self.assertEqual(series.points[-1], (series.as_of, 7404.27))
        self.assertEqual(series.market_state, "open")
        self.assertEqual(series.source, "CNBC")

    def test_cnbc_calls_a_stale_regular_session_closed(self):
        series = cnbc_series(
            fixture("cnbc-spx-1d.json"),
            fixture("cnbc-spx-quote.json"),
            KNOWN["^GSPC"],
            "day",
            1796152500 + 6 * 3600,
        )
        self.assertEqual(series.market_state, "closed")

    def test_coingecko_week_is_measured_from_seven_days_ago(self):
        data = fixture("coingecko-bitcoin-7d.json")
        series = coingecko_series(data, KNOWN["BTC-USD"], "week")
        assert_chart(self, series)
        self.assertEqual(
            series.points[0], (data["prices"][0][0] // 1000, data["prices"][0][1])
        )
        self.assertEqual(series.last, data["prices"][-1][1])
        self.assertEqual(series.source, "CoinGecko")


class ResolutionTests(unittest.TestCase):
    def test_aliases_need_no_network(self):
        for query, symbol in (
            ("S&P 500", "^GSPC"),
            ("the S&P 500 index", "^GSPC"),
            ("the Dow", "^DJI"),
            ("Dow Jones", "^DJI"),
            ("Nasdaq", "^IXIC"),
            ("nasdaq 100", "^NDX"),
            ("Russell 2000", "^RUT"),
            ("FTSE 100", "^FTSE"),
            ("Nikkei", "^N225"),
            ("bitcoin", "BTC-USD"),
            ("Ethereum price", "ETH-USD"),
            ("^gspc", "^GSPC"),
            ("btc-usd", "BTC-USD"),
        ):
            self.assertEqual(aliased(query).symbol, symbol, query)
        self.assertIsNone(aliased("Apple"))

    def test_searches_pick_the_real_listing(self):
        nvidia = choose_yahoo("nvidia", fixture("yahoo-search-nvidia.json")["quotes"])
        self.assertEqual(
            (nvidia.symbol, nvidia.name, nvidia.kind),
            ("NVDA", "NVIDIA Corporation", "stock"),
        )
        self.assertEqual(nvidia.nasdaq, ("NVDA", "stocks"))
        nasdaq = choose_nasdaq(
            "nvidia", fixture("nasdaq-autocomplete-nvidia.json")["data"]
        )
        self.assertEqual((nasdaq.symbol, nasdaq.name), ("NVDA", "NVIDIA Corporation"))
        apple = choose_nasdaq("AAPL", fixture("nasdaq-autocomplete-aapl.json")["data"])
        self.assertEqual((apple.symbol, apple.name), ("AAPL", "Apple Inc"))
        doge = choose_coin(
            "dogecoin", fixture("coingecko-search-dogecoin.json")["coins"]
        )
        self.assertEqual(doge, KNOWN["DOGE-USD"])

    def test_a_dotted_ticker_only_takes_an_exact_symbol(self):
        quotes = fixture("yahoo-search-brk.json")["quotes"]
        self.assertIsNone(choose_yahoo("BRK.B", quotes, strict=True))
        dashed = fixture("yahoo-search-brk-dash.json")["quotes"]
        found = choose_yahoo("BRK-B", dashed, strict=True)
        self.assertEqual(
            (found.symbol, found.nasdaq, found.cnbc),
            ("BRK-B", ("BRK.B", "stocks"), "BRK.B"),
        )

    def test_junk_search_hits_are_not_taken(self):
        self.assertIsNone(
            choose_nasdaq("S&P 500", fixture("nasdaq-autocomplete-sp500.json")["data"])
        )
        self.assertIsNone(
            choose_yahoo("qqqqzzz", fixture("yahoo-search-missing.json")["quotes"])
        )
        self.assertIsNone(
            choose_coin("qqqqzzz", fixture("coingecko-search-missing.json")["coins"])
        )


class Routes:
    def __init__(self, routes: list[tuple[str, object]]) -> None:
        self.routes = routes
        self.seen: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.seen.append(url)
        for prefix, answer in self.routes:
            if url.startswith(prefix):
                if isinstance(answer, int):
                    return httpx.Response(answer, text="Too Many Requests")
                return httpx.Response(
                    200, json=fixture(answer) if isinstance(answer, str) else answer
                )
        return httpx.Response(404, json={"error": "not routed"})


YAHOO_DOWN = [
    ("https://query1.finance.yahoo.com", 429),
    ("https://query2.finance.yahoo.com", 429),
]
NASDAQ = "https://api.nasdaq.com/api"
CNBC_QUOTE = "https://quote.cnbc.com/"
CNBC_CHART = "https://ts-api.cnbc.com/harmony/app/charts/1D.json"
COINGECKO = "https://api.coingecko.com/api/v3"


def run_series(
    routes: Routes, query: str, span: str, now: float = 1796152500
) -> Series:
    async def go():
        market = Market(
            httpx.AsyncClient(transport=httpx.MockTransport(routes)), clock=lambda: now
        )
        try:
            return await market.series(query, span)
        finally:
            await market.close()

    return asyncio.run(go())


class FallbackTests(unittest.TestCase):
    def test_yahoo_answers_first_when_it_can(self):
        routes = Routes(
            [
                (
                    "https://query1.finance.yahoo.com/v1/finance/search",
                    "yahoo-search-nvidia.json",
                ),
                (
                    "https://query1.finance.yahoo.com/v8/finance/chart/NVDA",
                    "yahoo-aapl-day.json",
                ),
            ]
        )
        series = run_series(routes, "Nvidia", "day")
        self.assertEqual(
            (series.symbol, series.name, series.source),
            ("NVDA", "NVIDIA Corporation", "Yahoo Finance"),
        )
        self.assertEqual(len(routes.seen), 2)
        chart = httpx.URL(routes.seen[1])
        self.assertEqual(chart.params["range"], "1d")
        self.assertEqual(chart.params["interval"], "5m")
        self.assertEqual(chart.params["includePrePost"], "false")

    def test_yahoo_429_on_both_hosts_falls_to_nasdaq(self):
        routes = Routes(
            YAHOO_DOWN
            + [
                (f"{NASDAQ}/autocomplete", "nasdaq-autocomplete-aapl.json"),
                (f"{NASDAQ}/quote/AAPL/chart", "nasdaq-aapl-chart.json"),
                (f"{NASDAQ}/quote/AAPL/info", "nasdaq-aapl-info.json"),
            ]
        )
        series = run_series(routes, "AAPL", "day")
        self.assertEqual(
            (series.symbol, series.source, series.reference), ("AAPL", "Nasdaq", 354.0)
        )
        order = [url.split("?")[0] for url in routes.seen]
        self.assertEqual(
            order[:2],
            [
                "https://query1.finance.yahoo.com/v1/finance/search",
                "https://query2.finance.yahoo.com/v1/finance/search",
            ],
        )
        self.assertEqual(
            order[3:5],
            [
                "https://query1.finance.yahoo.com/v8/finance/chart/AAPL",
                "https://query2.finance.yahoo.com/v8/finance/chart/AAPL",
            ],
        )
        self.assertEqual(
            set(order[5:]), {f"{NASDAQ}/quote/AAPL/chart", f"{NASDAQ}/quote/AAPL/info"}
        )

    def test_nasdaq_history_serves_longer_spans(self):
        routes = Routes(
            YAHOO_DOWN
            + [
                (f"{NASDAQ}/autocomplete", "nasdaq-autocomplete-aapl.json"),
                (f"{NASDAQ}/quote/AAPL/historical", "nasdaq-aapl-historical-year.json"),
                (f"{NASDAQ}/quote/AAPL/info", "nasdaq-aapl-info.json"),
            ]
        )
        series = run_series(routes, "AAPL", "year")
        self.assertEqual(
            (series.source, series.reference, len(series.points)),
            ("Nasdaq", 283.1, 252),
        )
        history = next(httpx.URL(url) for url in routes.seen if "/historical" in url)
        self.assertEqual(history.params["fromdate"], "2025-11-30")
        self.assertEqual(history.params["todate"], "2026-12-01")

    def test_an_index_nasdaq_lacks_falls_to_cnbc(self):
        routes = Routes(
            YAHOO_DOWN
            + [(CNBC_CHART, "cnbc-spx-1d.json"), (CNBC_QUOTE, "cnbc-spx-quote.json")]
        )
        series = run_series(routes, "S&P 500", "day")
        self.assertEqual(
            (series.symbol, series.name, series.source), ("^GSPC", "S&P 500", "CNBC")
        )
        self.assertFalse(any(url.startswith(NASDAQ) for url in routes.seen))

    def test_crypto_falls_to_coingecko(self):
        routes = Routes(
            YAHOO_DOWN
            + [(f"{COINGECKO}/coins/bitcoin/market_chart", "coingecko-bitcoin-7d.json")]
        )
        series = run_series(routes, "bitcoin", "week")
        self.assertEqual((series.symbol, series.source), ("BTC-USD", "CoinGecko"))
        self.assertTrue(any("days=7" in url for url in routes.seen))

    def test_an_unknown_name_is_a_plain_error(self):
        routes = Routes(
            [
                (
                    "https://query1.finance.yahoo.com/v1/finance/search",
                    "yahoo-search-missing.json",
                ),
                (f"{NASDAQ}/autocomplete", "nasdaq-autocomplete-missing.json"),
                (f"{COINGECKO}/search", "coingecko-search-missing.json"),
            ]
        )
        with self.assertRaises(MarketError) as caught:
            run_series(routes, "qqqqzzz", "day")
        self.assertEqual(
            str(caught.exception), "I couldn't find a stock called qqqqzzz"
        )

    def test_an_unchecked_ticker_nobody_knows_is_a_plain_error(self):
        routes = Routes(
            YAHOO_DOWN
            + [
                (f"{NASDAQ}/autocomplete", 429),
                (f"{COINGECKO}/search", 429),
                (f"{NASDAQ}/quote", "nasdaq-spx-info.json"),
            ]
        )
        with self.assertRaises(MarketError) as caught:
            run_series(routes, "QQQZ", "day")
        self.assertEqual(str(caught.exception), "I couldn't find a stock called QQQZ")

    def test_empty_data_everywhere_says_no_prices(self):
        empty = fixture("yahoo-aapl-day.json")
        empty["chart"]["result"][0]["timestamp"] = []
        routes = Routes(
            [
                ("https://query1.finance.yahoo.com/v8/finance/chart", empty),
                (f"{NASDAQ}/quote/COMP", "nasdaq-spx-info.json"),
                (CNBC_CHART, {"status": "ERROR", "statusMessage": "no bars"}),
                (CNBC_QUOTE, "cnbc-spx-quote.json"),
            ]
        )
        with self.assertRaises(MarketError) as caught:
            run_series(routes, "Nasdaq", "day")
        self.assertEqual(
            str(caught.exception), "No prices came back for Nasdaq Composite over today"
        )

    def test_every_service_down_says_so(self):
        routes = Routes(YAHOO_DOWN + [(CNBC_QUOTE, 503), (CNBC_CHART, 503)])
        with self.assertRaises(MarketError) as caught:
            run_series(routes, "the Dow", "day")
        self.assertIn("didn't answer", str(caught.exception))

    def test_resolve_returns_symbol_and_name(self):
        routes = Routes(
            [
                (
                    "https://query1.finance.yahoo.com/v1/finance/search",
                    "yahoo-search-nvidia.json",
                )
            ]
        )

        async def go():
            market = Market(httpx.AsyncClient(transport=httpx.MockTransport(routes)))
            try:
                return [
                    await market.resolve(each)
                    for each in ("nvidia", "Nvidia", "the Dow")
                ]
            finally:
                await market.close()

        self.assertEqual(
            asyncio.run(go()),
            [
                ("NVDA", "NVIDIA Corporation"),
                ("NVDA", "NVIDIA Corporation"),
                ("^DJI", "Dow Jones Industrial Average"),
            ],
        )
        self.assertEqual(len(routes.seen), 1)


TIME = st.integers(0, 4_000_000_000)
POINT = st.tuples(TIME, st.floats(0.0001, 1e7, allow_nan=False))


class SeriesProperties(unittest.TestCase):
    @settings(max_examples=200, deadline=None)
    @given(st.lists(POINT, min_size=1, max_size=3000, unique_by=lambda each: each[0]))
    def test_thinning_keeps_ends_extremes_and_order(self, points):
        points.sort()
        kept = thin(points)
        self.assertLessEqual(len(kept), MAX_POINTS)
        self.assertEqual(kept[0], points[0])
        self.assertEqual(kept[-1], points[-1])
        times = [at for at, _ in kept]
        self.assertEqual(times, sorted(set(times)))
        self.assertTrue(set(kept) <= set(points))
        prices = [price for _, price in points]
        self.assertIn(max(prices), [price for _, price in kept])
        self.assertIn(min(prices), [price for _, price in kept])
        if len(points) <= MAX_POINTS:
            self.assertEqual(kept, points)

    @settings(max_examples=200, deadline=None)
    @given(
        st.lists(
            st.tuples(
                st.one_of(st.none(), st.integers(0, 2**40), st.floats()),
                st.one_of(st.none(), st.floats(), st.text(max_size=8)),
            ),
            max_size=600,
        )
    )
    def test_tidy_never_keeps_a_value_it_was_not_given(self, raw):
        kept = tidy(raw)
        self.assertLessEqual(len(kept), MAX_POINTS)
        self.assertEqual([at for at, _ in kept], sorted({at for at, _ in kept}))
        self.assertTrue(all(math.isfinite(price) for _, price in kept))

    @settings(max_examples=200, deadline=None)
    @given(
        st.lists(POINT, min_size=2, max_size=900, unique_by=lambda each: each[0]),
        st.sampled_from(["day", "week", "month", "year", "five_years"]),
        st.one_of(st.none(), st.floats(0.01, 1e6)),
        st.one_of(st.none(), st.floats(0.01, 1e6)),
    )
    def test_change_is_measured_from_the_right_reference(
        self, points, span, last, close
    ):
        series = finished(
            APPLE, span, points, source="test", last=last, previous_close=close
        )
        ordered = sorted(points)
        expected_last = ordered[-1][1] if last is None else last
        expected_reference = close if span == "day" and close else ordered[0][1]
        self.assertEqual(series.last, expected_last)
        self.assertEqual(series.reference, expected_reference)
        self.assertAlmostEqual(series.change, expected_last - expected_reference)
        self.assertAlmostEqual(
            series.change_percent,
            (expected_last - expected_reference) / expected_reference * 100,
        )
        told = for_agent(series)
        self.assertNotIn("points", told)
        self.assertGreaterEqual(told["high"], told["low"])

    @settings(max_examples=100, deadline=None)
    @given(
        st.recursive(
            st.none()
            | st.booleans()
            | st.integers()
            | st.floats()
            | st.text(max_size=6),
            lambda inner: (
                st.lists(inner, max_size=4)
                | st.dictionaries(st.text(max_size=8), inner, max_size=4)
            ),
            max_leaves=20,
        )
    )
    def test_garbage_from_any_source_is_only_ever_unavailable(self, data):
        for parse in (
            lambda: yahoo_series(data, APPLE, "day", 0),
            lambda: nasdaq_intraday(data, data, APPLE),
            lambda: nasdaq_history(data, data, APPLE, "year"),
            lambda: cnbc_series(data, data, APPLE, "week", 0),
            lambda: coingecko_series(data, APPLE, "week"),
        ):
            try:
                parse()
            except Unavailable:
                pass


class AgentTests(unittest.TestCase):
    def test_the_agent_hears_compact_numbers_in_exchange_time(self):
        series = yahoo_series(
            fixture("yahoo-aapl-day.json"),
            APPLE,
            "day",
            open_time("yahoo-aapl-day.json"),
        )
        told = for_agent(series)
        self.assertEqual(
            set(told),
            {
                "name",
                "symbol",
                "kind",
                "currency",
                "span",
                "last",
                "change",
                "change_percent",
                "high",
                "low",
                "as_of",
                "market_state",
                "source",
                "note",
            },
        )
        self.assertEqual(told["last"], 350.89)
        self.assertEqual(told["change"], round(350.89 - 354.0, 2))
        self.assertEqual(
            told["change_percent"], round((350.89 - 354.0) / 354.0 * 100, 2)
        )
        self.assertTrue(told["as_of"].endswith("-05:00"))
        self.assertEqual(
            told["high"], round(max(price for _, price in series.points), 2)
        )

    def test_tiny_prices_keep_significant_digits(self):
        series = replace(
            finished(
                KNOWN["DOGE-USD"], "week", [(1, 0.0591), (2, 0.0593)], source="test"
            ),
            exchange_tz="UTC",
        )
        told = for_agent(series)
        self.assertEqual(told["last"], 0.0593)
        self.assertEqual(told["change"], 0.0002)


if __name__ == "__main__":
    unittest.main()
