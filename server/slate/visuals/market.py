import asyncio
import logging
import math
import re
import ssl
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

logger = logging.getLogger("slate.visuals.market")

Span = Literal["day", "week", "month", "year", "five_years"]
Kind = Literal["stock", "etf", "index", "crypto", "fund", "currency"]
MarketState = Literal["open", "closed", "pre", "post", "unknown"]

SPANS: tuple[Span, ...] = ("day", "week", "month", "year", "five_years")
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BROWSER_CIPHERS = "ECDHE+AESGCM:ECDHE+CHACHA20"
BROWSER = {"User-Agent": USER_AGENT}
JSON_BROWSER = {"User-Agent": USER_AGENT, "Accept": "application/json"}
YAHOO_HOSTS = (
    "https://query1.finance.yahoo.com",
    "https://query2.finance.yahoo.com",
)
NASDAQ_API = "https://api.nasdaq.com/api"
CNBC_QUOTE = "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
CNBC_CHART = "https://ts-api.cnbc.com/harmony/app/charts"
COINGECKO_API = "https://api.coingecko.com/api/v3"
YAHOO = "Yahoo Finance"
NASDAQ = "Nasdaq"
CNBC = "CNBC"
COINGECKO = "CoinGecko"
MAX_POINTS = 400
NEW_YORK = "America/New_York"
OPEN_MINUTE = 9 * 60 + 30
CLOSE_MINUTE = 16 * 60
STALE_SECONDS = 30 * 60
YAHOO_RANGES: dict[Span, tuple[str, str]] = {
    "day": ("1d", "5m"),
    "week": ("5d", "30m"),
    "month": ("1mo", "1d"),
    "year": ("1y", "1d"),
    "five_years": ("5y", "1wk"),
}
CNBC_RANGES: dict[Span, str] = {
    "day": "1D",
    "week": "5D",
    "month": "1M",
    "year": "1Y",
    "five_years": "5Y",
}
SPAN_DAYS: dict[Span, int] = {
    "day": 1,
    "week": 7,
    "month": 31,
    "year": 366,
    "five_years": 1827,
}
COINGECKO_DAYS: dict[Span, int] = {
    "day": 1,
    "week": 7,
    "month": 30,
    "year": 365,
    "five_years": 1825,
}
SPAN_WORDS: dict[Span, str] = {
    "day": "today",
    "week": "the past week",
    "month": "the past month",
    "year": "the past year",
    "five_years": "the past five years",
}
YAHOO_KINDS: dict[str, Kind] = {
    "EQUITY": "stock",
    "ETF": "etf",
    "INDEX": "index",
    "MUTUALFUND": "fund",
    "CRYPTOCURRENCY": "crypto",
    "CURRENCY": "currency",
}
NASDAQ_KINDS: dict[str, Kind] = {
    "STOCKS": "stock",
    "ETF": "etf",
    "INDEX": "index",
    "MUTUALFUNDS": "fund",
}
NASDAQ_CLASSES: dict[Kind, str] = {
    "stock": "stocks",
    "etf": "etf",
    "index": "index",
    "fund": "mutualfunds",
}
US_EXCHANGES = {"NMS", "NGM", "NCM", "NAS", "NYQ", "NYS", "ASE", "PCX", "BTS", "CBO"}
OTC_EXCHANGES = {"PNK", "OQB", "OQX", "OBB"}
NAME_SUFFIX = re.compile(
    r"\s+(?:Class [A-Z]\s+)?(?:Common Stock|Common Shares|Ordinary Shares|"
    r"Capital Stock|American Depositary Shares|Common Units|Depositary Shares)\b.*$",
    re.IGNORECASE,
)
NASDAQ_STAMP = re.compile(
    r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),\s+(\d{4})"
    r"(?:\s+(\d{1,2}):(\d{2})\s*([AaPp][Mm]))?"
)
MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun")
        + ("jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}
LEADING = ("the ", "$")
TRAILING = (
    " share price",
    " stock price",
    " price",
    " stocks",
    " stock",
    " shares",
    " index",
)


class MarketError(Exception):
    pass


class Unavailable(Exception):
    def __init__(self, reason: str, down: bool = False) -> None:
        super().__init__(reason)
        self.down = down


@dataclass(frozen=True)
class Instrument:
    symbol: str
    name: str
    kind: Kind
    exchange_tz: str = NEW_YORK
    currency: str = "USD"
    nasdaq: tuple[str, str] | None = None
    cnbc: str | None = None
    coingecko: str | None = None
    confirmed: bool = True


@dataclass(frozen=True)
class Series:
    symbol: str
    name: str
    currency: str
    kind: Kind
    span: Span
    points: list[tuple[int, float]] = field(default_factory=list)
    last: float = 0.0
    reference: float = 0.0
    change: float = 0.0
    change_percent: float = 0.0
    as_of: int = 0
    market_state: MarketState = "unknown"
    exchange_tz: str = NEW_YORK
    source: str = YAHOO


def index(symbol: str, name: str, cnbc: str, **extra) -> Instrument:
    return Instrument(symbol, name, "index", cnbc=cnbc, **extra)


def coin(symbol: str, name: str, coingecko: str, cnbc: str | None = None) -> Instrument:
    return Instrument(
        symbol, name, "crypto", "UTC", "USD", cnbc=cnbc, coingecko=coingecko
    )


KNOWN = {
    each.symbol: each
    for each in (
        index("^GSPC", "S&P 500", ".SPX"),
        index("^DJI", "Dow Jones Industrial Average", ".DJI"),
        index("^IXIC", "Nasdaq Composite", ".IXIC", nasdaq=("COMP", "index")),
        index("^NDX", "Nasdaq-100", ".NDX", nasdaq=("NDX", "index")),
        index("^RUT", "Russell 2000", ".RUT"),
        index("^VIX", "CBOE Volatility Index", ".VIX", exchange_tz="America/Chicago"),
        index("^NYA", "NYSE Composite", ".NYA"),
        index(
            "^FTSE", "FTSE 100", ".FTSE", exchange_tz="Europe/London", currency="GBP"
        ),
        index("^N225", "Nikkei 225", ".N225", exchange_tz="Asia/Tokyo", currency="JPY"),
        index("^GDAXI", "DAX", ".GDAXI", exchange_tz="Europe/Berlin", currency="EUR"),
        index("^FCHI", "CAC 40", ".FCHI", exchange_tz="Europe/Paris", currency="EUR"),
        index(
            "^HSI", "Hang Seng", ".HSI", exchange_tz="Asia/Hong_Kong", currency="HKD"
        ),
        index(
            "^STOXX50E",
            "Euro Stoxx 50",
            ".STOXX50E",
            exchange_tz="Europe/Zurich",
            currency="EUR",
        ),
        coin("BTC-USD", "Bitcoin", "bitcoin", "BTC.CM="),
        coin("ETH-USD", "Ethereum", "ethereum", "ETH.CM="),
        coin("SOL-USD", "Solana", "solana"),
        coin("XRP-USD", "XRP", "ripple"),
        coin("DOGE-USD", "Dogecoin", "dogecoin"),
        coin("ADA-USD", "Cardano", "cardano"),
        coin("LTC-USD", "Litecoin", "litecoin"),
        coin("BNB-USD", "BNB", "binancecoin"),
        coin("AVAX-USD", "Avalanche", "avalanche-2"),
        coin("DOT-USD", "Polkadot", "polkadot"),
    )
}
ALIASES = {
    "s&p 500": "^GSPC",
    "s&p500": "^GSPC",
    "s&p": "^GSPC",
    "s and p 500": "^GSPC",
    "s and p": "^GSPC",
    "sp500": "^GSPC",
    "sp 500": "^GSPC",
    "spx": "^GSPC",
    "dow": "^DJI",
    "dow jones": "^DJI",
    "dow jones industrial average": "^DJI",
    "dow jones industrials": "^DJI",
    "djia": "^DJI",
    "nasdaq": "^IXIC",
    "nasdaq composite": "^IXIC",
    "nasdaq 100": "^NDX",
    "nasdaq-100": "^NDX",
    "ndx": "^NDX",
    "russell 2000": "^RUT",
    "russell": "^RUT",
    "vix": "^VIX",
    "volatility": "^VIX",
    "nyse composite": "^NYA",
    "ftse 100": "^FTSE",
    "ftse": "^FTSE",
    "footsie": "^FTSE",
    "nikkei": "^N225",
    "nikkei 225": "^N225",
    "dax": "^GDAXI",
    "cac 40": "^FCHI",
    "cac": "^FCHI",
    "hang seng": "^HSI",
    "euro stoxx 50": "^STOXX50E",
    "stoxx 50": "^STOXX50E",
    "bitcoin": "BTC-USD",
    "btc": "BTC-USD",
    "ethereum": "ETH-USD",
    "ether": "ETH-USD",
    "eth": "ETH-USD",
    "solana": "SOL-USD",
    "xrp": "XRP-USD",
    "ripple": "XRP-USD",
    "dogecoin": "DOGE-USD",
    "doge": "DOGE-USD",
    "cardano": "ADA-USD",
    "litecoin": "LTC-USD",
    "bnb": "BNB-USD",
    "binance coin": "BNB-USD",
    "avalanche": "AVAX-USD",
    "polkadot": "DOT-USD",
}
NICKNAMES = {
    "google": "GOOGL",
    "facebook": "META",
    "berkshire": "BRK-B",
    "berkshire hathaway": "BRK-B",
}
TICKER = re.compile(r"^\^?[A-Za-z0-9]{1,10}(?:[.\-=][A-Za-z0-9]{1,4})?$")


def ascii_text(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text)
    kept = "".join(ch for ch in folded if 32 <= ord(ch) <= 126)
    return " ".join(kept.split())


def cleaned(query: str) -> str:
    text = ascii_text(query).lower().strip(" ?!.,'\"")
    changed = True
    while changed:
        changed = False
        for lead in LEADING:
            if text.startswith(lead) and len(text) > len(lead):
                text, changed = text[len(lead) :].strip(), True
        for trail in TRAILING:
            if text.endswith(trail) and len(text) > len(trail):
                text, changed = text[: -len(trail)].strip(), True
    return text


def symbol_key(symbol: str) -> str:
    return symbol.strip().lstrip("$").upper().replace(".", "-")


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9&]+", ascii_text(text).lower())


def name_fits(query: str, name: str) -> bool:
    wanted = words(query)
    have = words(name)
    return bool(wanted) and all(
        any(word == each or (len(each) > 1 and word.startswith(each)) for word in have)
        for each in wanted
    )


def dotted(text: str) -> bool:
    return bool(TICKER.match(text) and re.search(r"[A-Za-z0-9][.\-=][A-Za-z]", text))


def lookups(text: str) -> list[str]:
    nickname = NICKNAMES.get(text)
    if nickname:
        return [nickname]
    if dotted(text):
        return list(dict.fromkeys([text.upper(), symbol_key(text)]))
    return [text]


def company(name: str) -> str:
    return NAME_SUFFIX.sub("", ascii_text(name)).strip()


def aliased(query: str) -> Instrument | None:
    text = cleaned(query)
    symbol = ALIASES.get(text) or ALIASES.get(text.replace(".", ""))
    if symbol:
        return KNOWN[symbol]
    return KNOWN.get(symbol_key(query)) or KNOWN.get(symbol_key(text))


def us_listing(symbol: str, name: str, kind: Kind, otc: bool = False) -> Instrument:
    plain = symbol.replace("-", ".")
    nasdaq = None if otc else (plain, NASDAQ_CLASSES.get(kind, "stocks"))
    return Instrument(symbol, name, kind, nasdaq=nasdaq, cnbc=plain)


def from_yahoo_quote(quote: dict) -> Instrument:
    symbol = str(quote["symbol"])
    kind = YAHOO_KINDS[str(quote["quoteType"])]
    name = ascii_text(str(quote.get("longname") or quote.get("shortname") or symbol))
    exchange = str(quote.get("exchange") or "")
    if symbol in KNOWN:
        return KNOWN[symbol]
    if kind in ("stock", "etf", "fund") and exchange in US_EXCHANGES | OTC_EXCHANGES:
        return us_listing(symbol, name, kind, otc=exchange in OTC_EXCHANGES)
    return Instrument(symbol, name, kind, exchange_tz="", currency="")


def choose_yahoo(query: str, quotes: list, strict: bool = False) -> Instrument | None:
    usable = [
        each
        for each in quotes
        if isinstance(each, dict)
        and isinstance(each.get("symbol"), str)
        and each.get("quoteType") in YAHOO_KINDS
    ]
    wanted = symbol_key(cleaned(query))
    for each in usable:
        if symbol_key(each["symbol"]) == wanted:
            return from_yahoo_quote(each)
    if strict:
        return None
    fitting = [
        each
        for each in usable
        if name_fits(cleaned(query), str(each.get("longname") or ""))
        or name_fits(cleaned(query), str(each.get("shortname") or ""))
    ]
    fitting.sort(key=lambda each: each.get("exchange") not in US_EXCHANGES)
    return from_yahoo_quote(fitting[0]) if fitting else None


def choose_nasdaq(query: str, rows: list, strict: bool = False) -> Instrument | None:
    usable = [
        each
        for each in rows
        if isinstance(each, dict)
        and isinstance(each.get("symbol"), str)
        and each.get("asset") in NASDAQ_KINDS
    ]
    wanted = symbol_key(cleaned(query))
    exact = [each for each in usable if symbol_key(each["symbol"]) == wanted]
    fitting = [
        each
        for each in usable
        if each.get("asset") in ("STOCKS", "ETF")
        and name_fits(cleaned(query), company(str(each.get("name") or "")))
    ]
    chosen = (exact or ([] if strict else fitting) or [None])[0]
    if chosen is None:
        return None
    kind = NASDAQ_KINDS[chosen["asset"]]
    plain = chosen["symbol"].upper()
    name = company(str(chosen.get("name") or plain)) or plain
    return Instrument(
        plain.replace(".", "-") if kind != "index" else plain,
        name,
        kind,
        nasdaq=(plain, NASDAQ_CLASSES[kind]),
        cnbc=plain if kind != "index" else None,
    )


def choose_coin(query: str, coins: list, strict: bool = False) -> Instrument | None:
    text = cleaned(query)
    fitting = [
        each
        for each in coins
        if isinstance(each, dict)
        and isinstance(each.get("id"), str)
        and isinstance(each.get("symbol"), str)
        and text
        in (
            str(each.get("name") or "").lower(),
            each["symbol"].lower(),
            each["id"].lower(),
        )
    ]
    ranked = sorted(
        fitting,
        key=lambda each: (
            each.get("market_cap_rank")
            if isinstance(each.get("market_cap_rank"), int)
            else 10**9
        ),
    )
    if not ranked:
        return None
    best = ranked[0]
    symbol = f"{best['symbol'].upper()}-USD"
    if symbol in KNOWN:
        return KNOWN[symbol]
    return coin(symbol, ascii_text(str(best.get("name") or best["id"])), best["id"])


def number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value) if math.isfinite(value) else None
    if not isinstance(value, str):
        return None
    text = value.replace("$", "").replace(",", "").replace("%", "").strip()
    if text.startswith("+"):
        text = text[1:]
    try:
        parsed = float(text)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def thin(
    points: list[tuple[int, float]], limit: int = MAX_POINTS
) -> list[tuple[int, float]]:
    if len(points) <= limit:
        return list(points)
    count = len(points)
    prices = [price for _, price in points]
    keep = {round(step * (count - 1) / (limit - 3)) for step in range(limit - 2)}
    keep.add(prices.index(max(prices)))
    keep.add(prices.index(min(prices)))
    return [points[each] for each in sorted(keep)]


def tidy(points: list[tuple[object, object]]) -> list[tuple[int, float]]:
    latest: dict[int, float] = {}
    for at, price in points:
        stamp = number(at)
        value = number(price)
        if stamp is None or value is None:
            continue
        latest[int(stamp)] = value
    return thin(sorted(latest.items()))


def finished(
    instrument: Instrument,
    span: Span,
    points: list[tuple[object, object]],
    *,
    source: str,
    name: str = "",
    kind: Kind | None = None,
    currency: str = "",
    exchange_tz: str = "",
    last: float | None = None,
    as_of: float | None = None,
    previous_close: float | None = None,
    market_state: MarketState = "unknown",
) -> Series:
    kept = tidy(points)
    if len(kept) < 2:
        raise Unavailable(f"{source} returned {len(kept)} usable prices")
    last = kept[-1][1] if last is None else last
    as_of = kept[-1][0] if as_of is None else as_of
    reference = previous_close if span == "day" and previous_close else kept[0][1]
    if not reference or reference <= 0:
        raise Unavailable(f"{source} gave no usable reference price ({reference!r})")
    change = last - reference
    return Series(
        symbol=instrument.symbol,
        name=instrument.name if instrument.confirmed else (name or instrument.name),
        currency=currency or instrument.currency or "USD",
        kind=kind or instrument.kind,
        span=span,
        points=kept,
        last=last,
        reference=reference,
        change=change,
        change_percent=change / reference * 100,
        as_of=int(as_of),
        market_state=market_state,
        exchange_tz=exchange_tz or instrument.exchange_tz or "UTC",
        source=source,
    )


def extended(
    points: list[tuple[int, float]], at: float | None, price: float | None
) -> list[tuple[int, float]]:
    if at is None or price is None or not points or at <= points[-1][0]:
        return points
    return [*points, (int(at), price)]


def yahoo_state(meta: dict, now: float, kind: Kind) -> MarketState:
    if kind == "crypto":
        return "open"
    periods = meta.get("currentTradingPeriod")
    if not isinstance(periods, dict):
        return "unknown"
    extended_hours = bool(meta.get("hasPrePostMarketData", True))
    for state, key in (("open", "regular"), ("pre", "pre"), ("post", "post")):
        window = periods.get(key)
        if not isinstance(window, dict):
            continue
        start, end = number(window.get("start")), number(window.get("end"))
        if start is not None and end is not None and start <= now < end:
            return state if state == "open" or extended_hours else "closed"
    return "closed"


def yahoo_series(
    data: object, instrument: Instrument, span: Span, now: float
) -> Series:
    try:
        chart = data["chart"]
        if chart.get("error") or not chart.get("result"):
            raise Unavailable(f"Yahoo has no chart: {chart.get('error')!r}")
        result = chart["result"][0]
        meta = result["meta"]
        stamps = result.get("timestamp") or []
        closes = result["indicators"]["quote"][0].get("close") or []
        kind = YAHOO_KINDS.get(str(meta.get("instrumentType")), instrument.kind)
        name = ascii_text(str(meta.get("longName") or meta.get("shortName") or ""))
        previous = number(meta.get("previousClose")) or number(
            meta.get("chartPreviousClose")
        )
        return finished(
            instrument,
            span,
            list(zip(stamps, closes, strict=False)),
            source=YAHOO,
            name=name,
            kind=kind,
            currency=str(meta.get("currency") or ""),
            exchange_tz=str(meta.get("exchangeTimezoneName") or ""),
            last=number(meta.get("regularMarketPrice")),
            as_of=number(meta.get("regularMarketTime")),
            previous_close=previous,
            market_state=yahoo_state(meta, now, kind),
        )
    except (KeyError, IndexError, TypeError, AttributeError) as error:
        raise Unavailable(f"Yahoo's chart was malformed: {error!r}") from error


def nasdaq_payload(data: object) -> dict:
    if not isinstance(data, dict):
        raise Unavailable("Nasdaq answered with something other than an object")
    payload = data.get("data")
    if not isinstance(payload, dict):
        status = data.get("status") if isinstance(data.get("status"), dict) else {}
        raise Unavailable(f"Nasdaq has no data: {status.get('bCodeMessage')!r}")
    return payload


def nasdaq_time(text: object, zone_name: str = NEW_YORK) -> float | None:
    found = NASDAQ_STAMP.search(text) if isinstance(text, str) else None
    if not found:
        return None
    month = MONTHS.get(found.group(1).lower())
    if month is None:
        return None
    hour, minute = 16, 0
    if found.group(4):
        hour = int(found.group(4)) % 12 + (12 if found.group(6).lower() == "pm" else 0)
        minute = int(found.group(5))
    try:
        local = datetime(
            int(found.group(3)),
            month,
            int(found.group(2)),
            hour,
            minute,
            tzinfo=zone(zone_name),
        )
    except ValueError:
        return None
    return local.timestamp()


def nasdaq_day(text: object) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        day = datetime.strptime(text.strip(), "%m/%d/%Y")
    except ValueError:
        return None
    return day.replace(hour=16, tzinfo=zone(NEW_YORK)).timestamp()


def nasdaq_state(status: object) -> MarketState:
    text = str(status or "").lower()
    if "pre" in text:
        return "pre"
    if "after" in text or "post" in text:
        return "post"
    if "open" in text:
        return "open"
    if "close" in text:
        return "closed"
    return "unknown"


def eastern_wall(milliseconds: object) -> float | None:
    value = number(milliseconds)
    if value is None:
        return None
    try:
        wall = datetime.fromtimestamp(value / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return wall.replace(tzinfo=zone(NEW_YORK)).timestamp()


def regular_session(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    eastern = zone(NEW_YORK)
    kept = []
    for at, price in points:
        local = datetime.fromtimestamp(at, eastern)
        minute = local.hour * 60 + local.minute
        if OPEN_MINUTE <= minute <= CLOSE_MINUTE:
            kept.append((at, price))
    return kept if len(kept) >= 2 else points


def nasdaq_quote(info: object) -> tuple[float | None, float | None, MarketState]:
    try:
        payload = nasdaq_payload(info)
        primary = payload.get("primaryData") or {}
        return (
            number(primary.get("lastSalePrice")),
            nasdaq_time(primary.get("lastTradeTimestamp")),
            nasdaq_state(payload.get("marketStatus")),
        )
    except (Unavailable, AttributeError) as error:
        logger.warning("slate.visuals.market: Nasdaq quote unreadable: %r", error)
        return None, None, "unknown"


def nasdaq_intraday(
    chart: object, info: object | None, instrument: Instrument
) -> Series:
    payload = nasdaq_payload(chart)
    try:
        rows = payload.get("chart") or []
        raw = [
            (eastern_wall(row.get("x")), number(row.get("y")))
            for row in rows
            if isinstance(row, dict)
        ]
        points = regular_session(
            [(at, price) for at, price in raw if at is not None and price is not None]
        )
        _, _, state = (
            nasdaq_quote(info) if info is not None else (None, None, "unknown")
        )
        return finished(
            instrument,
            "day",
            points,
            source=NASDAQ,
            name=company(str(payload.get("company") or "")),
            exchange_tz=NEW_YORK,
            last=number(payload.get("lastSalePrice")),
            as_of=nasdaq_time(payload.get("timeAsOf")),
            previous_close=number(payload.get("previousClose")),
            market_state=state,
        )
    except (KeyError, TypeError, AttributeError) as error:
        raise Unavailable(f"Nasdaq's chart was malformed: {error!r}") from error


def nasdaq_history(
    history: object, info: object | None, instrument: Instrument, span: Span
) -> Series:
    payload = nasdaq_payload(history)
    try:
        rows = (payload.get("tradesTable") or {}).get("rows") or []
        points = sorted(
            (stamp, price)
            for stamp, price in (
                (nasdaq_day(row.get("date")), number(row.get("close")))
                for row in rows
                if isinstance(row, dict)
            )
            if stamp is not None and price is not None
        )
        last, quoted, state = (
            nasdaq_quote(info) if info is not None else (None, None, "unknown")
        )
        points = extended(points, quoted, last)
        return finished(
            instrument,
            span,
            points,
            source=NASDAQ,
            exchange_tz=NEW_YORK,
            last=last if quoted is not None else None,
            as_of=quoted,
            market_state=state,
        )
    except (KeyError, TypeError, AttributeError) as error:
        raise Unavailable(f"Nasdaq's history was malformed: {error!r}") from error


def cnbc_time(text: object) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
    except ValueError:
        return None


def cnbc_quote(data: object) -> dict:
    try:
        found = data["FormattedQuoteResult"]["FormattedQuote"]
        quote = found[0] if isinstance(found, list) else found
    except (KeyError, IndexError, TypeError) as error:
        raise Unavailable(f"CNBC's quote was malformed: {error!r}") from error
    if not isinstance(quote, dict) or quote.get("code") not in (0, "0"):
        raise Unavailable("CNBC has no quote for this symbol")
    return quote


def cnbc_state(quote: dict, now: float, kind: Kind) -> MarketState:
    if kind == "crypto":
        return "open"
    status = str(quote.get("curmktstatus") or "")
    quoted = cnbc_time(quote.get("last_time"))
    if status == "REG_MKT":
        if quoted is not None and now - quoted <= STALE_SECONDS:
            return "open"
        return "closed"
    if status == "PRE_MKT":
        return "pre"
    if status == "POST_MKT":
        return "post"
    return "unknown"


def cnbc_series(
    chart: object, quote_data: object, instrument: Instrument, span: Span, now: float
) -> Series:
    quote = cnbc_quote(quote_data)
    try:
        if chart.get("status") == "ERROR":
            raise Unavailable(f"CNBC has no chart: {chart.get('statusMessage')!r}")
        bars = chart["barData"]["priceBars"] or []
        points = sorted(
            (at / 1000, price)
            for at, price in (
                (number(bar.get("tradeTimeinMills")), number(bar.get("close")))
                for bar in bars
                if isinstance(bar, dict)
            )
            if at is not None and price is not None
        )
    except (KeyError, TypeError, AttributeError) as error:
        raise Unavailable(f"CNBC's chart was malformed: {error!r}") from error
    if not points:
        raise Unavailable("CNBC returned no prices")
    local = zone(instrument.exchange_tz)
    end = points[-1][0]
    if span == "day":
        today = datetime.fromtimestamp(end, local).date()
        points = [
            (at, price)
            for at, price in points
            if datetime.fromtimestamp(at, local).date() == today
        ]
    else:
        start = end - timedelta(days=SPAN_DAYS[span]).total_seconds()
        points = [(at, price) for at, price in points if at >= start]
    last = number(quote.get("last"))
    quoted = cnbc_time(quote.get("last_time"))
    if span != "day" or (
        quoted is not None
        and datetime.fromtimestamp(quoted, local).date()
        == datetime.fromtimestamp(end, local).date()
    ):
        points = extended(points, quoted, last)
    return finished(
        instrument,
        span,
        points,
        source=CNBC,
        name=ascii_text(str(quote.get("name") or "")),
        currency=str(quote.get("currencyCode") or ""),
        last=last,
        as_of=quoted,
        previous_close=number(quote.get("previous_day_closing")),
        market_state=cnbc_state(quote, now, instrument.kind),
    )


def coingecko_series(data: object, instrument: Instrument, span: Span) -> Series:
    try:
        prices = data["prices"]
        points = [
            (number(row[0]) / 1000, row[1])
            for row in prices
            if isinstance(row, list) and len(row) == 2 and number(row[0]) is not None
        ]
    except (KeyError, TypeError) as error:
        raise Unavailable(f"CoinGecko's chart was malformed: {error!r}") from error
    return finished(
        instrument,
        span,
        points,
        source=COINGECKO,
        currency="USD",
        exchange_tz="UTC",
        market_state="open",
    )


def rounded(value: float) -> float:
    if abs(value) >= 1:
        return round(value, 2)
    return float(f"{value:.4g}")


def local_stamp(at: int, zone_name: str) -> str:
    return datetime.fromtimestamp(at, zone(zone_name)).isoformat(timespec="minutes")


def for_agent(series: Series) -> dict:
    prices = [price for _, price in series.points] + [series.last]
    return {
        "name": series.name,
        "symbol": series.symbol,
        "kind": series.kind,
        "currency": series.currency,
        "span": series.span,
        "last": rounded(series.last),
        "change": rounded(series.change),
        "change_percent": round(series.change_percent, 2),
        "high": rounded(max(prices)),
        "low": rounded(min(prices)),
        "as_of": local_stamp(series.as_of, series.exchange_tz),
        "market_state": series.market_state,
        "source": series.source,
        "note": "Slate shows this chart on its screen. Answer from these numbers.",
    }


def browser_tls() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.set_ciphers(BROWSER_CIPHERS)
    return context


Fetcher = Callable[[Instrument, Span], Awaitable[Series]]
Searcher = Callable[[str, bool], Awaitable[Instrument | None]]


class Market:
    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.client = client or httpx.AsyncClient(
            timeout=10, verify=browser_tls(), headers=BROWSER, follow_redirects=True
        )
        self.clock = clock
        self.found: dict[str, Instrument] = {}

    async def get(
        self, url: str, params: dict | None = None, headers: dict | None = None
    ) -> object:
        try:
            response = await self.client.get(
                url, params=params, headers=headers or BROWSER
            )
        except httpx.HTTPError as error:
            logger.warning("slate.visuals.market: %s did not answer: %r", url, error)
            raise Unavailable(f"no answer from {url}: {error!r}", down=True) from error
        status = response.status_code
        if status == 429 or status >= 500 or status in (401, 403):
            logger.warning(
                "slate.visuals.market: %s refused with HTTP %s for %s",
                url,
                status,
                params,
            )
            raise Unavailable(f"HTTP {status} from {url}", down=status != 401)
        if status != 200:
            logger.warning(
                "slate.visuals.market: %s answered HTTP %s for %s", url, status, params
            )
            raise Unavailable(f"HTTP {status} from {url}")
        try:
            return response.json()
        except ValueError as error:
            logger.warning("slate.visuals.market: %s sent something not JSON", url)
            raise Unavailable(f"non-JSON answer from {url}", down=True) from error

    async def search_yahoo(self, query: str, strict: bool) -> Instrument | None:
        last: Unavailable | None = None
        for host in YAHOO_HOSTS:
            try:
                data = await self.get(
                    f"{host}/v1/finance/search",
                    {"q": query, "quotesCount": 10, "newsCount": 0},
                )
            except Unavailable as error:
                last = error
                continue
            quotes = data.get("quotes") if isinstance(data, dict) else None
            return choose_yahoo(
                query, quotes if isinstance(quotes, list) else [], strict
            )
        raise last or Unavailable("Yahoo search had no host", down=True)

    async def search_nasdaq(self, query: str, strict: bool) -> Instrument | None:
        data = await self.get(
            f"{NASDAQ_API}/autocomplete/slookup/10", {"search": query}, JSON_BROWSER
        )
        rows = data.get("data") if isinstance(data, dict) else None
        return choose_nasdaq(query, rows if isinstance(rows, list) else [], strict)

    async def search_coingecko(self, query: str, strict: bool) -> Instrument | None:
        data = await self.get(f"{COINGECKO_API}/search", {"query": cleaned(query)})
        coins = data.get("coins") if isinstance(data, dict) else None
        return choose_coin(query, coins if isinstance(coins, list) else [], strict)

    async def searching(
        self, name: str, search: Searcher, query: str, text: str
    ) -> Instrument | None:
        strict = dotted(text)
        for each in lookups(text):
            found = await search(each, strict)
            if found:
                logger.info(
                    "slate.visuals.market: %r resolved to %s (%s) by %s search",
                    query,
                    found.symbol,
                    found.name,
                    name,
                )
                return found
        return None

    async def instrument(self, query: str) -> Instrument:
        text = cleaned(query)
        if not text:
            raise MarketError("Say which stock, index, or coin to look up")
        known = aliased(query)
        if known:
            return known
        if text in self.found:
            return self.found[text]
        down = []
        for name, search in (
            (YAHOO, self.search_yahoo),
            (NASDAQ, self.search_nasdaq),
            (COINGECKO, self.search_coingecko),
        ):
            try:
                found = await self.searching(name, search, query, text)
            except Unavailable as error:
                logger.warning(
                    "slate.visuals.market: %s search failed for %r: %s",
                    name,
                    query,
                    error,
                )
                down.append(name)
                continue
            if found:
                self.found[text] = found
                return found
        if down and TICKER.match(text):
            logger.warning(
                "slate.visuals.market: %s down, trying %r as an unchecked ticker",
                down,
                query,
            )
            symbol = text.upper()
            plain = symbol.replace("-", ".")
            return Instrument(
                symbol,
                symbol,
                "stock",
                nasdaq=(plain, "stocks"),
                cnbc=plain,
                confirmed=False,
            )
        if down:
            raise MarketError(
                "The stock lookup services didn't answer, "
                f"so I couldn't look up {query}"
            )
        raise MarketError(f"I couldn't find a stock called {query}")

    async def resolve(self, query: str) -> tuple[str, str]:
        found = await self.instrument(query)
        if not found.confirmed:
            raise MarketError(f"I couldn't confirm a stock called {query}")
        return found.symbol, found.name

    async def from_yahoo(self, instrument: Instrument, span: Span) -> Series:
        chart_range, interval = YAHOO_RANGES[span]
        last: Unavailable | None = None
        for host in YAHOO_HOSTS:
            try:
                data = await self.get(
                    f"{host}/v8/finance/chart/{instrument.symbol}",
                    {
                        "range": chart_range,
                        "interval": interval,
                        "includePrePost": "false",
                    },
                )
            except Unavailable as error:
                if not error.down:
                    raise
                last = error
                continue
            return yahoo_series(data, instrument, span, self.clock())
        raise last or Unavailable("Yahoo had no host", down=True)

    async def optional(self, url: str, params: dict, headers: dict) -> object | None:
        try:
            return await self.get(url, params, headers)
        except Unavailable as error:
            logger.warning("slate.visuals.market: optional %s skipped: %s", url, error)
            return None

    async def from_nasdaq(self, instrument: Instrument, span: Span) -> Series:
        symbol, asset = instrument.nasdaq
        base = f"{NASDAQ_API}/quote/{symbol}"
        info_call = self.optional(f"{base}/info", {"assetclass": asset}, JSON_BROWSER)
        if span == "day":
            chart, info = await asyncio.gather(
                self.get(f"{base}/chart", {"assetclass": asset}, JSON_BROWSER),
                info_call,
            )
            return nasdaq_intraday(chart, info, instrument)
        today = datetime.fromtimestamp(self.clock(), zone(NEW_YORK)).date()
        start = today - timedelta(days=SPAN_DAYS[span])
        history, info = await asyncio.gather(
            self.get(
                f"{base}/historical",
                {
                    "assetclass": asset,
                    "fromdate": start.isoformat(),
                    "todate": today.isoformat(),
                    "limit": 9999,
                },
                JSON_BROWSER,
            ),
            info_call,
        )
        return nasdaq_history(history, info, instrument, span)

    async def from_cnbc(self, instrument: Instrument, span: Span) -> Series:
        chart, quote = await asyncio.gather(
            self.get(
                f"{CNBC_CHART}/{CNBC_RANGES[span]}.json", {"symbol": instrument.cnbc}
            ),
            self.get(
                CNBC_QUOTE,
                {
                    "symbols": instrument.cnbc,
                    "requestMethod": "itv",
                    "noform": 1,
                    "partnerId": 2,
                    "fund": 1,
                    "exthrs": 1,
                    "output": "json",
                    "events": 1,
                },
            ),
        )
        return cnbc_series(chart, quote, instrument, span, self.clock())

    async def from_coingecko(self, instrument: Instrument, span: Span) -> Series:
        data = await self.get(
            f"{COINGECKO_API}/coins/{instrument.coingecko}/market_chart",
            {"vs_currency": "usd", "days": COINGECKO_DAYS[span]},
        )
        return coingecko_series(data, instrument, span)

    def plan(self, instrument: Instrument) -> list[tuple[str, Fetcher]]:
        steps: list[tuple[str, Fetcher]] = [(YAHOO, self.from_yahoo)]
        if instrument.kind == "crypto" and instrument.coingecko:
            steps.append((COINGECKO, self.from_coingecko))
        if instrument.nasdaq and instrument.kind != "crypto":
            steps.append((NASDAQ, self.from_nasdaq))
        if instrument.cnbc:
            steps.append((CNBC, self.from_cnbc))
        return steps

    async def series(self, query: str, span: Span) -> Series:
        if span not in SPANS:
            raise MarketError(
                f"I can chart a day, week, month, year, or five years, not {span}"
            )
        instrument = await self.instrument(query)
        failures: list[Unavailable] = []
        for name, fetch in self.plan(instrument):
            try:
                series = await fetch(instrument, span)
            except Unavailable as error:
                logger.warning(
                    "slate.visuals.market: %s gave no %s series for %s: %s",
                    name,
                    span,
                    instrument.symbol,
                    error,
                )
                failures.append(error)
                continue
            logger.info(
                "slate.visuals.market: %r %s from %s, %s points, last %s %s",
                query,
                span,
                name,
                len(series.points),
                series.last,
                series.currency,
            )
            return series
        label = instrument.name or query
        if not instrument.confirmed and not all(each.down for each in failures):
            raise MarketError(f"I couldn't find a stock called {query}")
        if any(each.down for each in failures):
            raise MarketError(
                f"The market data services didn't answer for {label}. "
                "Try again in a minute."
            )
        raise MarketError(f"No prices came back for {label} over {SPAN_WORDS[span]}")

    async def close(self) -> None:
        await self.client.aclose()
