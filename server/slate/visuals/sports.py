import asyncio
import logging
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger("slate.visuals.sports")

SITE = "https://site.web.api.espn.com/apis/site/v2/sports"
STANDINGS = "https://site.web.api.espn.com/apis/v2/sports"
SOURCE = "ESPN"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ESPN_ZONE = "America/New_York"
RECENT_DAYS = 10
NEARBY_DAYS = 1
STALE_PRE_HOURS = 6
ABBREVIATION_LIMIT = 4
POSTSEASON = 3
When = Literal["auto", "live", "last", "next"]
State = Literal["pre", "in", "post"]
Kind = Literal["goal", "penalty", "own_goal", "red_card", "yellow_card"]
WHENS = ("auto", "live", "last", "next")
STATES = ("pre", "in", "post")
SHOWN_KINDS = ("goal", "penalty", "own_goal", "red_card")
UNREADABLE = (
    KeyError,
    IndexError,
    TypeError,
    ValueError,
    AttributeError,
    OverflowError,
    StopIteration,
)
DROPPED_WORDS = {"fc", "cf", "afc", "sc", "the", "club"}
TEAM_ALIASES = {
    "barca": "barcelona",
    "psg": "paris saint germain",
    "man united": "manchester united",
    "man utd": "manchester united",
    "man u": "manchester united",
    "man city": "manchester city",
    "spurs": "tottenham hotspur",
    "tottenham": "tottenham hotspur",
    "inter": "internazionale",
    "inter milan": "internazionale",
    "milan": "ac milan",
    "juve": "juventus",
    "atleti": "atletico madrid",
    "real": "real madrid",
    "bayern": "bayern munich",
    "dortmund": "borussia dortmund",
    "bvb": "borussia dortmund",
    "gladbach": "borussia monchengladbach",
    "wolves": "wolverhampton wanderers",
    "forest": "nottingham forest",
    "villa": "aston villa",
    "leverkusen": "bayer leverkusen",
}


class SportsError(Exception):
    pass


@dataclass(frozen=True)
class League:
    key: str
    sport: str
    name: str
    aliases: tuple[str, ...] = ()
    many_teams: bool = False

    @property
    def soccer(self) -> bool:
        return self.sport == "soccer"


LEAGUES = (
    League("eng.1", "soccer", "Premier League", ("epl", "english premier league")),
    League("esp.1", "soccer", "La Liga", ("laliga", "spanish league")),
    League("ger.1", "soccer", "Bundesliga", ("german league",)),
    League("ita.1", "soccer", "Serie A", ("italian league",)),
    League("fra.1", "soccer", "Ligue 1", ("ligue un", "french league")),
    League("usa.1", "soccer", "MLS", ("major league soccer",)),
    League("eng.2", "soccer", "Championship", ("efl championship",)),
    League("ned.1", "soccer", "Eredivisie", ("dutch league",)),
    League("por.1", "soccer", "Primeira Liga", ("liga portugal",)),
    League("mex.1", "soccer", "Liga MX", ("mexican league",)),
    League("uefa.champions", "soccer", "Champions League", ("ucl",)),
    League("uefa.europa", "soccer", "Europa League", ("uel",)),
    League("uefa.europa.conf", "soccer", "Conference League", ("uecl",)),
    League("eng.fa", "soccer", "FA Cup", ("the fa cup",)),
    League("eng.league_cup", "soccer", "League Cup", ("carabao cup", "efl cup")),
    League("fifa.world", "soccer", "World Cup", ("fifa world cup",)),
    League("uefa.euro", "soccer", "Euro", ("euros", "european championship")),
    League("nba", "basketball", "NBA"),
    League("nfl", "football", "NFL"),
    League("mlb", "baseball", "MLB"),
    League("nhl", "hockey", "NHL"),
    League(
        "college-football",
        "football",
        "College Football",
        ("ncaaf", "cfb", "ncaa football"),
        True,
    ),
    League(
        "mens-college-basketball",
        "basketball",
        "College Basketball",
        ("ncaab", "ncaa basketball", "march madness"),
        True,
    ),
)
BY_KEY = {league.key: league for league in LEAGUES}


@dataclass(frozen=True)
class Side:
    name: str
    short: str
    abbreviation: str
    color: str
    alternate_color: str
    score: int | None
    winner: bool | None
    record: str = ""
    id: str = ""


@dataclass(frozen=True)
class Event:
    side: Literal["home", "away"]
    minute: str
    player: str
    kind: Kind


@dataclass(frozen=True)
class Match:
    id: str
    sport: str
    league_key: str
    league_name: str
    home: Side
    away: Side
    state: State
    clock: str
    detail: str
    kickoff: int
    venue: str
    events: list[Event] = field(default_factory=list)
    source: str = SOURCE
    fetched_at: int = 0
    completed: bool = False


@dataclass(frozen=True)
class Team:
    id: str
    sport: str
    league_key: str
    name: str
    short: str
    abbreviation: str
    nickname: str
    location: str
    color: str
    alternate_color: str


@dataclass(frozen=True)
class Row:
    rank: int
    team: str
    abbreviation: str
    played: int
    goal_difference: int | None
    points: int | None
    color: str
    wins: int
    draws: int | None
    losses: int
    group: str = ""


@dataclass(frozen=True)
class Standings:
    league_name: str
    season: str
    rows: list[Row] = field(default_factory=list)
    source: str = SOURCE


def folded(text: object) -> str:
    plain = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in plain if ord(ch) < 128)


def normal(text: object) -> str:
    lowered = folded(text).lower().replace("&", " and ").replace("-", " ")
    kept = re.sub(r"[^a-z0-9 ]", "", lowered).split()
    return " ".join(word for word in kept if word not in DROPPED_WORDS)


def hex_color(value: object) -> str:
    text = str(value or "").strip().lstrip("#")
    return text.upper() if re.fullmatch(r"[0-9A-Fa-f]{6}", text) else ""


def league_named(text: str) -> League:
    wanted = normal(text)
    for league in LEAGUES:
        names = {normal(league.key), normal(league.name)} | {
            normal(alias) for alias in league.aliases
        }
        if wanted in names or wanted.removeprefix("the ") in names:
            return league
    raise SportsError(f"I don't know a league called {text}")


def leagues_for(sport: str | None) -> list[League]:
    if not sport:
        return list(LEAGUES)
    wanted = normal(sport)
    chosen = [league for league in LEAGUES if normal(league.sport) == wanted]
    if chosen:
        return chosen
    return [league_named(sport)]


def epoch(text: object) -> int:
    stamp = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return int(stamp.timestamp())


def score_of(value: object) -> int | None:
    if isinstance(value, dict):
        value = value.get("value", value.get("displayValue"))
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return int(value)
    text = str(value).strip()
    return int(text) if text.isdigit() else None


def record_of(competitor: dict) -> str:
    records = competitor.get("records") or competitor.get("record") or []
    if isinstance(records, list):
        for each in records:
            if isinstance(each, dict) and each.get("summary"):
                return str(each["summary"])
    if isinstance(records, str):
        return records
    return ""


def side_from(competitor: dict, state: str) -> Side:
    team = competitor["team"]
    name = str(team.get("displayName") or team.get("name") or "")
    if not name:
        raise SportsError("ESPN sent a team with no name")
    winner = competitor.get("winner")
    return Side(
        name=name,
        short=str(team.get("shortDisplayName") or name),
        abbreviation=str(team.get("abbreviation") or "")[:ABBREVIATION_LIMIT],
        color=hex_color(team.get("color")),
        alternate_color=hex_color(team.get("alternateColor")),
        score=None if state == "pre" else score_of(competitor.get("score")),
        winner=winner if state == "post" and isinstance(winner, bool) else None,
        record=record_of(competitor),
        id=str(team.get("id") or competitor.get("id") or ""),
    )


def detail_kind(detail: dict) -> Kind | None:
    if detail.get("ownGoal"):
        return "own_goal"
    if detail.get("scoringPlay"):
        return "penalty" if detail.get("penaltyKick") else "goal"
    if detail.get("redCard"):
        return "red_card"
    if detail.get("yellowCard"):
        return "yellow_card"
    return None


def minute_order(minute: str, seconds: object) -> tuple[float, float]:
    found = re.match(r"\s*(\d+)'?(?:\s*\+\s*(\d+))?", minute)
    if found:
        return float(found.group(1)), float(found.group(2) or 0)
    if isinstance(seconds, int | float) and not isinstance(seconds, bool):
        return float(seconds) / 60, 0.0
    return float("inf"), 0.0


def events_from(details: object, home_id: str, away_id: str) -> list[Event]:
    if not isinstance(details, list):
        return []
    found = []
    for position, detail in enumerate(details):
        if not isinstance(detail, dict) or detail.get("shootout"):
            continue
        kind = detail_kind(detail)
        if kind not in SHOWN_KINDS:
            continue
        team = detail.get("team") if isinstance(detail.get("team"), dict) else {}
        team_id = str(team.get("id") or "")
        side = "home" if team_id == home_id else "away" if team_id == away_id else None
        if side is None:
            continue
        clock = detail.get("clock") if isinstance(detail.get("clock"), dict) else {}
        minute = str(clock.get("displayValue") or "")
        athletes = detail.get("athletesInvolved")
        first = athletes[0] if isinstance(athletes, list) and athletes else {}
        player = ""
        if isinstance(first, dict):
            player = str(first.get("shortName") or first.get("displayName") or "")
        order = minute_order(minute, clock.get("value"))
        found.append((order, position, Event(side, minute, player, kind)))
    return [event for _, _, event in sorted(found, key=lambda item: item[:2])]


def detail_text(kind: dict, state: str) -> str:
    short = str(kind.get("shortDetail") or "")
    if state == "pre" and short.lower() in ("", "scheduled"):
        return str(kind.get("detail") or short)
    return short or str(kind.get("detail") or "")


def match_from(
    event: dict,
    league_key: str,
    league_name: str,
    sport: str,
    fetched_at: float,
) -> Match:
    try:
        competition = event["competitions"][0]
        status = competition.get("status") or event["status"]
        kind = status["type"]
        state = kind["state"]
        if state not in STATES:
            raise SportsError(f"ESPN sent an unknown match state {state!r}")
        competitors = competition["competitors"]
        home = next(each for each in competitors if each.get("homeAway") == "home")
        away = next(each for each in competitors if each.get("homeAway") == "away")
        home_side = side_from(home, state)
        away_side = side_from(away, state)
        venue = competition.get("venue") or event.get("venue") or {}
        league = event.get("league") if isinstance(event.get("league"), dict) else {}
        key = str(league.get("slug") or league_key)
        known = BY_KEY.get(key)
        return Match(
            id=str(event["id"]),
            sport=known.sport if known else sport,
            league_key=key,
            league_name=(
                known.name
                if known
                else str(league.get("shortName") or league.get("abbreviation") or "")
                or league_name
            ),
            home=home_side,
            away=away_side,
            state=state,
            clock=str(status.get("displayClock") or ""),
            detail=detail_text(kind, state),
            kickoff=epoch(event.get("date") or competition["date"]),
            venue=str(venue.get("fullName") or "") if isinstance(venue, dict) else "",
            events=events_from(competition.get("details"), home_side.id, away_side.id),
            fetched_at=int(fetched_at),
            completed=bool(kind.get("completed")) and state == "post",
        )
    except SportsError:
        raise
    except UNREADABLE as error:
        raise SportsError("ESPN sent a match I couldn't read") from error


def matches_from(
    data: object, league_key: str, league_name: str, sport: str, fetched_at: float
) -> list[Match]:
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise SportsError("ESPN's answer had no list of matches")
    found = []
    for event in data["events"]:
        try:
            found.append(match_from(event, league_key, league_name, sport, fetched_at))
        except SportsError as error:
            logger.warning(
                "slate.visuals.sports: skipped an unreadable %s event: %s",
                league_key,
                error,
            )
    return sorted(found, key=lambda each: each.kickoff)


def scoreboard_from(data: object, league: League, fetched_at: float) -> list[Match]:
    return matches_from(data, league.key, league.name, league.sport, fetched_at)


def schedule_from(data: object, home: League, fetched_at: float) -> list[Match]:
    return matches_from(data, home.key, home.name, home.sport, fetched_at)


def teams_from(data: object, league: League) -> list[Team]:
    try:
        entries = data["sports"][0]["leagues"][0]["teams"]
        if not isinstance(entries, list):
            raise SportsError("ESPN's team list was not a list")
    except SportsError:
        raise
    except UNREADABLE as error:
        raise SportsError(
            f"ESPN sent a {league.name} team list I couldn't read"
        ) from error
    teams = []
    for entry in entries:
        team = entry.get("team") if isinstance(entry, dict) else None
        if not isinstance(team, dict) or not team.get("id"):
            continue
        name = str(team.get("displayName") or team.get("name") or "")
        if not name:
            continue
        teams.append(
            Team(
                id=str(team["id"]),
                sport=league.sport,
                league_key=league.key,
                name=name,
                short=str(team.get("shortDisplayName") or name),
                abbreviation=str(team.get("abbreviation") or ""),
                nickname=str(team.get("nickname") or team.get("name") or ""),
                location=str(team.get("location") or ""),
                color=hex_color(team.get("color")),
                alternate_color=hex_color(team.get("alternateColor")),
            )
        )
    return teams


def team_score(query: str, team: Team) -> int:
    if not query:
        return 0
    if query in (normal(team.name), normal(team.short)):
        return 5
    if query in (normal(each) for each in team.nickname.split("/")):
        return 4
    if len(query) <= ABBREVIATION_LIMIT and query == team.abbreviation.lower():
        return 4
    if query == normal(team.location):
        return 2
    wanted = query.split()
    have = normal(team.name).split()
    if all(word in have for word in wanted):
        return 1
    return 0


def choose_team(query: str, teams: list[Team]) -> Team | None:
    plain = normal(query)
    aliased = TEAM_ALIASES.get(plain, "")
    best: Team | None = None
    best_score = 0
    seen: set[tuple[str, str]] = set()
    for team in teams:
        key = (team.sport, team.id)
        if key in seen:
            continue
        seen.add(key)
        score = max(team_score(plain, team) * 2, team_score(aliased, team) * 2 - 1)
        if score > best_score:
            best, best_score = team, score
    return best


def involves(match: Match, team_id: str) -> bool:
    return team_id in (match.home.id, match.away.id)


def local_day(at: float, zone: ZoneInfo) -> date:
    return datetime.fromtimestamp(at, zone).date()


def pick(matches: list[Match], when: When, now: float, zone: ZoneInfo) -> Match | None:
    ordered = sorted(matches, key=lambda each: each.kickoff)
    live = [each for each in ordered if each.state == "in"]
    finished = [each for each in ordered if each.state == "post" and each.completed]
    upcoming = [
        each
        for each in ordered
        if each.state == "pre" and each.kickoff >= now - STALE_PRE_HOURS * 3600
    ]
    if when == "live":
        return live[0] if live else None
    if when == "last":
        return finished[-1] if finished else None
    if when == "next":
        return upcoming[0] if upcoming else None
    if live:
        return live[0]
    today = local_day(now, zone)
    todays = [
        each for each in finished + upcoming if local_day(each.kickoff, zone) == today
    ]
    if todays:
        return min(todays, key=lambda each: abs(each.kickoff - now))
    recent = [each for each in finished if now - each.kickoff <= RECENT_DAYS * 86400]
    if recent:
        return recent[-1]
    return upcoming[0] if upcoming else None


def stat_number(stats: dict, name: str) -> int | None:
    stat = stats.get(name)
    if not isinstance(stat, dict):
        return None
    value = stat.get("value")
    if isinstance(value, int | float) and not isinstance(value, bool):
        return int(value)
    text = str(stat.get("displayValue") or "").replace("+", "").strip()
    return int(text) if re.fullmatch(r"-?\d+", text) else None


def standings_from(data: object, league: League, colors: dict[str, str]) -> Standings:
    try:
        children = data.get("children")
        if not isinstance(children, list):
            children = [data] if isinstance(data.get("standings"), dict) else []
        rows = []
        season = ""
        for child in children:
            if not isinstance(child, dict) or not isinstance(
                child.get("standings"), dict
            ):
                continue
            table = child["standings"]
            season = season or str(
                table.get("seasonDisplayName") or table.get("season") or ""
            )
            group = str(child.get("name") or "") if len(children) > 1 else ""
            entries = (
                table.get("entries") if isinstance(table.get("entries"), list) else []
            )
            group_rows = []
            for position, entry in enumerate(entries, start=1):
                row = row_from(entry, league, colors, group, position)
                if row:
                    group_rows.append(row)
            rows.extend(sorted(group_rows, key=lambda each: each.rank))
        if not season and isinstance(data.get("seasons"), list) and data["seasons"]:
            first = data["seasons"][0]
            season = str(first.get("displayName") or first.get("year") or "")
    except UNREADABLE as error:
        raise SportsError(
            f"ESPN sent {league.name} standings I couldn't read"
        ) from error
    if not rows:
        raise SportsError(f"ESPN has no standings for the {league.name}")
    return Standings(league_name=league.name, season=season, rows=rows)


def row_from(
    entry: object, league: League, colors: dict[str, str], group: str, position: int
) -> Row | None:
    if not isinstance(entry, dict) or not isinstance(entry.get("team"), dict):
        return None
    team = entry["team"]
    stats_list = entry.get("stats") if isinstance(entry.get("stats"), list) else []
    stats = {
        str(each["name"]): each
        for each in stats_list
        if isinstance(each, dict) and each.get("name")
    }
    wins = stat_number(stats, "wins") or 0
    losses = stat_number(stats, "losses") or 0
    ties = stat_number(stats, "ties")
    played = stat_number(stats, "gamesPlayed")
    if played is None:
        played = wins + losses + (ties or 0)
    rank = stat_number(stats, "rank") or stat_number(stats, "playoffSeed") or position
    return Row(
        rank=rank,
        team=str(team.get("shortDisplayName") or team.get("displayName") or ""),
        abbreviation=str(team.get("abbreviation") or "")[:ABBREVIATION_LIMIT],
        played=played,
        goal_difference=stat_number(stats, "pointDifferential")
        if league.soccer
        else None,
        points=stat_number(stats, "points") if league.soccer else None,
        color=colors.get(str(team.get("id") or ""), ""),
        wins=wins,
        draws=ties if league.soccer else None,
        losses=losses,
        group=group,
    )


def colored(side: Side, colors: dict[str, tuple[str, str]]) -> Side:
    if side.color or side.id not in colors:
        return side
    color, alternate = colors[side.id]
    return replace(side, color=color, alternate_color=side.alternate_color or alternate)


def kickoff_text(at: int) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="minutes")


def side_for_agent(side: Side) -> dict:
    told = {"team": side.name, "score": side.score}
    if side.record:
        told["record"] = side.record
    return told


def for_agent(match: Match) -> dict:
    told = {
        "league": match.league_name,
        "state": {"pre": "not started", "in": "live", "post": "finished"}[match.state],
        "status": match.detail,
        "kickoff_utc": kickoff_text(match.kickoff),
        "home": side_for_agent(match.home),
        "away": side_for_agent(match.away),
        "venue": match.venue,
        "source": match.source,
        "note": "Slate shows this scoreboard on its screen. Answer from these facts.",
    }
    if match.state == "in":
        told["clock"] = match.clock
    if match.state == "post" and match.completed:
        if match.home.winner:
            told["winner"] = match.home.name
        elif match.away.winner:
            told["winner"] = match.away.name
        elif match.home.score is not None and match.home.score == match.away.score:
            told["winner"] = "draw"
    if match.events:
        told["events"] = [
            {
                "team": (match.home if event.side == "home" else match.away).name,
                "minute": event.minute,
                "player": event.player,
                "kind": event.kind,
            }
            for event in match.events
        ]
    return told


def standings_for_agent(standings: Standings) -> dict:
    rows = []
    for row in standings.rows:
        told = {"rank": row.rank, "team": row.team, "played": row.played}
        if row.points is not None:
            told["points"] = row.points
            told["goal_difference"] = row.goal_difference
        else:
            told["wins"] = row.wins
            told["losses"] = row.losses
        if row.group:
            told["group"] = row.group
        rows.append(told)
    return {
        "league": standings.league_name,
        "season": standings.season,
        "rows": rows,
        "source": standings.source,
        "note": "Slate shows this table on its screen. Answer from these facts.",
    }


class Sports:
    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
        zone: str = ESPN_ZONE,
    ) -> None:
        self.client = client or httpx.AsyncClient(
            timeout=10, headers={"User-Agent": USER_AGENT}, follow_redirects=True
        )
        self.clock = clock
        self.zone = ZoneInfo(zone)
        self.teams: dict[str, list[Team]] = {}

    async def get(self, url: str, params: dict | None = None) -> dict:
        try:
            response = await self.client.get(url, params=params)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as error:
            logger.warning(
                "slate.visuals.sports: %s failed for %s: %r", url, params, error
            )
            raise SportsError("ESPN didn't answer") from error
        if not isinstance(data, dict):
            logger.warning("slate.visuals.sports: %s sent a non-object", url)
            raise SportsError("ESPN sent something I couldn't read")
        return data

    async def league_teams(self, league: League) -> list[Team]:
        cached = self.teams.get(league.key)
        if cached is not None:
            return cached
        params = {"limit": 1000} if league.many_teams else None
        data = await self.get(f"{SITE}/{league.sport}/{league.key}/teams", params)
        teams = teams_from(data, league)
        self.teams[league.key] = teams
        logger.info(
            "slate.visuals.sports: cached %s teams for %s", len(teams), league.key
        )
        return teams

    async def team(self, query: str, sport: str | None = None) -> Team:
        if not normal(query):
            raise SportsError("Say which team to look up")
        leagues = leagues_for(sport)
        answers = await asyncio.gather(
            *(self.league_teams(league) for league in leagues), return_exceptions=True
        )
        teams: list[Team] = []
        failed = 0
        for league, answer in zip(leagues, answers, strict=True):
            if isinstance(answer, SportsError):
                logger.warning(
                    "slate.visuals.sports: no %s teams: %s", league.key, answer
                )
                failed += 1
                continue
            if isinstance(answer, BaseException):
                raise answer
            teams.extend(answer)
        found = choose_team(query, teams)
        if found:
            logger.info(
                "slate.visuals.sports: %r is %s (%s %s)",
                query,
                found.name,
                found.league_key,
                found.id,
            )
            return found
        if failed == len(leagues):
            raise SportsError("ESPN didn't answer")
        raise SportsError(f"I couldn't find a team called {query}")

    def colors(self, sport: str) -> dict[str, tuple[str, str]]:
        found: dict[str, tuple[str, str]] = {}
        for teams in self.teams.values():
            for team in teams:
                if team.sport == sport and team.color and team.id not in found:
                    found[team.id] = (team.color, team.alternate_color)
        return found

    def painted(self, match: Match) -> Match:
        colors = self.colors(match.sport)
        return replace(
            match, home=colored(match.home, colors), away=colored(match.away, colors)
        )

    async def schedule(self, team: Team) -> list[Match]:
        home = BY_KEY[team.league_key]
        now = self.clock()
        if home.soccer:
            base = f"{SITE}/soccer/all/teams/{team.id}/schedule"
            calls = [self.get(base), self.get(base, {"fixture": "true"})]
        else:
            base = f"{SITE}/{home.sport}/{home.key}/teams/{team.id}/schedule"
            calls = [self.get(base), self.get(base, {"seasontype": POSTSEASON})]
        answers = await asyncio.gather(*calls, return_exceptions=True)
        matches: dict[str, Match] = {}
        failures = 0
        for answer in answers:
            if isinstance(answer, SportsError):
                failures += 1
                continue
            if isinstance(answer, BaseException):
                raise answer
            try:
                found = schedule_from(answer, home, now)
            except SportsError as error:
                logger.warning(
                    "slate.visuals.sports: %s schedule unreadable: %s", team.name, error
                )
                failures += 1
                continue
            for match in found:
                if involves(match, team.id):
                    matches[match.id] = match
        if failures == len(answers):
            raise SportsError(f"ESPN didn't send {team.name}'s schedule")
        return list(matches.values())

    async def board(self, league: League, day: date) -> list[Match]:
        data = await self.get(
            f"{SITE}/{league.sport}/{league.key}/scoreboard",
            {"dates": day.strftime("%Y%m%d")},
        )
        return scoreboard_from(data, league, self.clock())

    async def today(self, team: Team, scheduled: list[Match]) -> list[Match]:
        now = self.clock()
        keys = [team.league_key] + [
            each.league_key
            for each in scheduled
            if abs(each.kickoff - now) <= NEARBY_DAYS * 86400
        ]
        leagues = [BY_KEY[key] for key in dict.fromkeys(keys) if key in BY_KEY]
        day = local_day(now, ZoneInfo(ESPN_ZONE))
        answers = await asyncio.gather(
            *(self.board(league, day) for league in leagues), return_exceptions=True
        )
        found = []
        for league, answer in zip(leagues, answers, strict=True):
            if isinstance(answer, SportsError):
                logger.warning(
                    "slate.visuals.sports: today's %s scoreboard failed: %s",
                    league.key,
                    answer,
                )
                continue
            if isinstance(answer, BaseException):
                raise answer
            found.extend(each for each in answer if involves(each, team.id))
        return found

    async def detailed(self, match: Match) -> Match:
        league = BY_KEY.get(match.league_key)
        if league is None:
            return match
        eastern = ZoneInfo(ESPN_ZONE)
        days = dict.fromkeys(
            [local_day(match.kickoff, eastern), local_day(match.kickoff, UTC)]
        )
        for day in days:
            try:
                board = await self.board(league, day)
            except SportsError as error:
                logger.warning(
                    "slate.visuals.sports: no scoreboard to detail match %s: %s",
                    match.id,
                    error,
                )
                return match
            for each in board:
                if each.id == match.id:
                    return each
        logger.warning(
            "slate.visuals.sports: match %s missing from %s scoreboards %s",
            match.id,
            league.key,
            list(days),
        )
        return match

    async def find(
        self, team: str, when: When = "auto", sport: str | None = None
    ) -> Match:
        if when not in WHENS:
            raise SportsError(f"I can look for a live, last, or next game, not {when}")
        found = await self.team(team, sport)
        scheduled = await self.schedule(found)
        boards = await self.today(found, scheduled)
        merged = {each.id: each for each in scheduled}
        merged.update({each.id: each for each in boards})
        match = pick(list(merged.values()), when, self.clock(), self.zone)
        if match is None:
            raise SportsError(
                {
                    "live": f"{found.name} aren't playing right now",
                    "last": f"I couldn't find a finished game for {found.name}",
                    "next": f"{found.name} have no upcoming game on ESPN",
                    "auto": (
                        f"I couldn't find a recent or upcoming game for {found.name}"
                    ),
                }[when]
            )
        if match.id not in {each.id for each in boards}:
            match = await self.detailed(match)
        match = self.painted(match)
        logger.info(
            "slate.visuals.sports: %r %s is %s %s-%s %s (%s)",
            team,
            when,
            match.home.short,
            match.home.score,
            match.away.score,
            match.away.short,
            match.detail,
        )
        return match

    async def scoreboard(self, league: str, day: date | None = None) -> list[Match]:
        found = league_named(league)
        day = day or local_day(self.clock(), self.zone)
        matches = await self.board(found, day)
        if not matches:
            noun = "matches" if found.soccer else "games"
            raise SportsError(
                f"There are no {found.name} {noun} on {day:%A, %B} {day.day}"
            )
        try:
            await self.league_teams(found)
        except SportsError as error:
            logger.warning(
                "slate.visuals.sports: no colors for %s: %s", found.key, error
            )
        return [self.painted(each) for each in matches]

    async def standings(self, league: str) -> Standings:
        found = league_named(league)
        data = await self.get(f"{STANDINGS}/{found.sport}/{found.key}/standings")
        try:
            teams = await self.league_teams(found)
        except SportsError as error:
            logger.warning(
                "slate.visuals.sports: no colors for %s: %s", found.key, error
            )
            teams = []
        colors = {team.id: team.color for team in teams if team.color}
        return standings_from(data, found, colors)

    async def close(self) -> None:
        await self.client.aclose()
