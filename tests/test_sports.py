import asyncio
import copy
import json
import unittest
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from slate.visuals.sports import (
    BY_KEY,
    Match,
    Sports,
    SportsError,
    choose_team,
    for_agent,
    hex_color,
    league_named,
    match_from,
    pick,
    schedule_from,
    scoreboard_from,
    side_from,
    standings_for_agent,
    standings_from,
    teams_from,
)

FIXTURES = Path(__file__).parent / "fixtures/visuals/sports"
NOW = datetime(2026, 12, 1, 19, 40, tzinfo=UTC).timestamp()
EASTERN = ZoneInfo("America/New_York")
EPL = BY_KEY["eng.1"]
TEAM_FILES = {
    "soccer/eng.1": "espn-eng1-teams.json",
    "soccer/esp.1": "espn-esp1-teams.json",
    "soccer/fra.1": "espn-fra1-teams.json",
    "soccer/usa.1": "espn-usa1-teams.json",
    "basketball/nba": "espn-nba-teams.json",
}


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def all_teams() -> list:
    found = []
    for key, name in TEAM_FILES.items():
        found.extend(teams_from(fixture(name), BY_KEY[key.split("/")[1]]))
    return found


def epl_day(day: str) -> list[Match]:
    return scoreboard_from(fixture(f"espn-eng1-scoreboard-{day}.json"), EPL, NOW)


def named(matches: list[Match], home: str) -> Match:
    return next(each for each in matches if each.home.abbreviation == home)


def espn(request: httpx.Request) -> httpx.Response:
    path = request.url.path.removeprefix("/apis/site/v2/sports/")
    params = request.url.params
    if path.endswith("/teams"):
        name = TEAM_FILES.get(path.removesuffix("/teams"))
        if name:
            return httpx.Response(200, json=fixture(name))
    if path == "soccer/all/teams/359/schedule":
        if params.get("fixture") == "true":
            return httpx.Response(200, json=fixture("espn-arsenal-fixtures.json"))
        return httpx.Response(200, json=fixture("espn-arsenal-results.json"))
    if path == "soccer/eng.1/scoreboard" and params.get("dates") in (
        "20261201",
        "20261129",
    ):
        return httpx.Response(
            200, json=fixture(f"espn-eng1-scoreboard-{params['dates']}.json")
        )
    if path == "soccer/esp.1/scoreboard" and params.get("dates") == "20261122":
        return httpx.Response(200, json=fixture("espn-esp1-scoreboard-20261122.json"))
    if request.url.path == "/apis/v2/sports/soccer/eng.1/standings":
        return httpx.Response(200, json=fixture("espn-eng1-standings.json"))
    return httpx.Response(404, json={"code": 404, "message": "not recorded"})


def with_sports(call, handler=espn, now: float = NOW):
    async def go():
        sports = Sports(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)), clock=lambda: now
        )
        try:
            return await call(sports)
        finally:
            await sports.close()

    return asyncio.run(go())


class ScoreboardParsingTests(unittest.TestCase):
    def test_a_past_day_reads_every_match_with_scores_and_colors(self):
        matches = epl_day("20261129")
        self.assertEqual(len(matches), 6)
        arsenal = named(matches, "ARS")
        self.assertEqual(
            (arsenal.home.name, arsenal.away.short), ("Arsenal", "Man City")
        )
        self.assertEqual((arsenal.home.score, arsenal.away.score), (2, 2))
        self.assertEqual((arsenal.home.winner, arsenal.away.winner), (False, False))
        self.assertEqual((arsenal.home.color, arsenal.away.color), ("E20520", "99C5EA"))
        self.assertEqual(arsenal.home.record, "9-2-1")
        self.assertEqual(
            (arsenal.state, arsenal.detail, arsenal.clock), ("post", "FT", "90'+8'")
        )
        self.assertTrue(arsenal.completed)
        self.assertEqual(arsenal.venue, "Emirates Stadium")
        self.assertEqual(
            arsenal.kickoff, int(datetime(2026, 11, 29, 16, 30, tzinfo=UTC).timestamp())
        )
        self.assertEqual(
            (arsenal.league_key, arsenal.league_name, arsenal.source),
            ("eng.1", "Premier League", "ESPN"),
        )
        self.assertEqual(
            [each.kickoff for each in matches], sorted(each.kickoff for each in matches)
        )

    def test_goals_come_in_minute_order_without_yellow_cards(self):
        arsenal = named(epl_day("20261129"), "ARS")
        self.assertEqual(
            [
                (each.minute, each.side, each.player, each.kind)
                for each in arsenal.events
            ],
            [
                ("34'", "away", "E. Haaland", "goal"),
                ("40'", "home", "K. Havertz", "goal"),
                ("48'", "away", "E. Fernández", "goal"),
                ("83'", "home", "J. Timber", "goal"),
            ],
        )

    def test_penalties_own_goals_and_red_cards_are_labelled(self):
        matches = epl_day("20261129")
        everton = named(matches, "EVE")
        self.assertEqual(
            [(e.minute, e.side, e.kind) for e in everton.events],
            [("5'", "away", "goal"), ("25'", "home", "own_goal")],
        )
        brighton = named(matches, "BHA")
        self.assertEqual(
            [(e.side, e.player, e.kind) for e in brighton.events],
            [("away", "H. Barnes", "penalty")],
        )
        fulham = named(matches, "FUL")
        self.assertEqual(
            [(e.minute, e.side, e.kind) for e in fulham.events],
            [
                ("21'", "away", "goal"),
                ("28'", "home", "penalty"),
                ("62'", "away", "goal"),
                ("90'+6'", "away", "red_card"),
            ],
        )
        sunderland = named(matches, "SUN")
        self.assertEqual(
            [e.kind for e in sunderland.events], ["red_card", "goal", "goal"]
        )
        palace = named(matches, "CRY")
        self.assertEqual(
            [e.minute for e in palace.events], ["38'", "48'", "80'", "90'", "90'+5'"]
        )

    def test_two_red_cards_and_an_own_goal_in_one_match(self):
        league = BY_KEY["esp.1"]
        matches = scoreboard_from(
            fixture("espn-esp1-scoreboard-20261122.json"), league, NOW
        )
        barcelona = named(matches, "BAR")
        kinds = [each.kind for each in barcelona.events]
        self.assertEqual(kinds.count("red_card"), 2)
        self.assertEqual(kinds.count("own_goal"), 1)
        self.assertNotIn("yellow_card", kinds)
        goals = [e for e in barcelona.events if e.kind != "red_card"]
        self.assertEqual(
            (
                sum(e.side == "home" for e in goals),
                sum(e.side == "away" for e in goals),
            ),
            (barcelona.home.score, barcelona.away.score),
        )

    def test_a_match_not_yet_started_has_no_score(self):
        (match,) = epl_day("20261201")
        self.assertEqual(match.state, "pre")
        self.assertEqual((match.home.score, match.away.score), (None, None))
        self.assertEqual((match.home.winner, match.away.winner), (None, None))
        self.assertEqual(match.detail, "Tue, December 1st at 3:00 PM EST")
        self.assertEqual(match.events, [])

    def test_an_nba_night_reads_records_and_colors(self):
        matches = scoreboard_from(
            fixture("espn-nba-scoreboard-20261130.json"), BY_KEY["nba"], NOW
        )
        self.assertEqual(len(matches), 7)
        rockets = named(matches, "HOU")
        self.assertEqual(
            (rockets.home.score, rockets.away.score, rockets.away.short),
            (110, 105, "Lakers"),
        )
        self.assertTrue(rockets.home.winner)
        self.assertEqual(rockets.away.color, "552583")
        self.assertRegex(rockets.away.record, r"^\d+-\d+$")
        self.assertTrue(
            all(
                each.sport == "basketball" and each.detail == "Final"
                for each in matches
            )
        )
        self.assertTrue(all(len(each.home.abbreviation) <= 4 for each in matches))

    def test_missing_colors_stay_empty(self):
        competitor = fixture("espn-eng1-scoreboard-20261129.json")["events"][0][
            "competitions"
        ][0]["competitors"][0]
        competitor = copy.deepcopy(competitor)
        competitor["team"].pop("color")
        competitor["team"]["alternateColor"] = "not a color"
        side = side_from(competitor, "post")
        self.assertEqual((side.color, side.alternate_color), ("", ""))
        self.assertEqual(hex_color("#81d6ac"), "81D6AC")
        self.assertEqual(hex_color(None), "")


class ScheduleTests(unittest.TestCase):
    def test_arsenal_results_span_every_competition(self):
        results = schedule_from(fixture("espn-arsenal-results.json"), EPL, NOW)
        self.assertEqual(len(results), 24)
        self.assertTrue(all("359" in (each.home.id, each.away.id) for each in results))
        self.assertTrue(
            {"eng.1", "uefa.champions", "eng.league_cup"}
            <= {each.league_key for each in results}
        )
        self.assertTrue(all(each.state == "post" for each in results))
        friendly = next(each for each in results if each.league_key == "club.friendly")
        self.assertEqual(friendly.league_name, "Club Friendly")
        self.assertEqual(results[-1].home.color, "")

    def test_arsenal_fixtures_are_upcoming(self):
        fixtures = schedule_from(fixture("espn-arsenal-fixtures.json"), EPL, NOW)
        self.assertTrue(
            all(each.state == "pre" and each.kickoff > NOW for each in fixtures)
        )
        self.assertEqual(fixtures[0].away.short, "Arsenal")


class StandingsTests(unittest.TestCase):
    def test_the_premier_league_table(self):
        colors = {
            team.id: team.color
            for team in teams_from(fixture("espn-eng1-teams.json"), EPL)
        }
        table = standings_from(fixture("espn-eng1-standings.json"), EPL, colors)
        self.assertEqual(table.league_name, "Premier League")
        self.assertEqual(table.season, "2026-27 English Premier League")
        self.assertEqual([row.rank for row in table.rows], list(range(1, 21)))
        top = table.rows[0]
        self.assertEqual(
            (
                top.rank,
                top.team,
                top.abbreviation,
                top.played,
                top.goal_difference,
                top.points,
                top.color,
            ),
            (1, "Arsenal", "ARS", 12, 10, 29, "E20520"),
        )
        self.assertEqual((top.wins, top.draws, top.losses), (9, 2, 1))
        told = standings_for_agent(table)
        self.assertEqual(
            told["rows"][0],
            {
                "rank": 1,
                "team": "Arsenal",
                "played": 12,
                "points": 29,
                "goal_difference": 10,
            },
        )

    def test_standings_without_colors_still_read(self):
        table = standings_from(fixture("espn-eng1-standings.json"), EPL, {})
        self.assertTrue(all(row.color == "" for row in table.rows))

    def test_a_cup_with_no_table_is_an_error(self):
        with self.assertRaises(SportsError):
            standings_from(
                {"uid": "s:600~l:40", "name": "FA Cup"}, BY_KEY["eng.fa"], {}
            )


class TeamMatchingTests(unittest.TestCase):
    def setUp(self):
        self.teams = all_teams()

    def test_common_names_find_the_right_club(self):
        for query, name in (
            ("Arsenal", "Arsenal"),
            ("arsenal fc", "Arsenal"),
            ("Man United", "Manchester United"),
            ("man utd", "Manchester United"),
            ("Manchester City", "Manchester City"),
            ("Spurs", "Tottenham Hotspur"),
            ("Barca", "Barcelona"),
            ("Barça", "Barcelona"),
            ("Real Madrid", "Real Madrid"),
            ("PSG", "Paris Saint-Germain"),
            ("Inter Miami", "Inter Miami CF"),
            ("Lakers", "Los Angeles Lakers"),
            ("Celtics", "Boston Celtics"),
            ("Magpies", "Newcastle United"),
        ):
            found = choose_team(query, self.teams)
            self.assertIsNotNone(found, query)
            self.assertEqual(found.name, name, query)

    def test_nonsense_finds_nobody(self):
        self.assertIsNone(choose_team("Qwxyz Rovers", self.teams))
        self.assertIsNone(choose_team("", self.teams))

    def test_league_names(self):
        for text, key in (
            ("Premier League", "eng.1"),
            ("the EPL", "eng.1"),
            ("La Liga", "esp.1"),
            ("Champions League", "uefa.champions"),
            ("MLS", "usa.1"),
            ("NBA", "nba"),
            ("carabao cup", "eng.league_cup"),
            ("eng.1", "eng.1"),
        ):
            self.assertEqual(league_named(text).key, key, text)
        with self.assertRaises(SportsError):
            league_named("Quidditch League")


class PickTests(unittest.TestCase):
    def setUp(self):
        results = schedule_from(fixture("espn-arsenal-results.json"), EPL, NOW)
        fixtures = schedule_from(fixture("espn-arsenal-fixtures.json"), EPL, NOW)
        self.matches = results + fixtures
        self.last = max(results, key=lambda each: each.kickoff)
        self.next = min(fixtures, key=lambda each: each.kickoff)

    def test_without_a_live_match_auto_takes_the_recent_result(self):
        self.assertEqual(pick(self.matches, "auto", NOW, EASTERN), self.last)
        self.assertEqual(pick(self.matches, "last", NOW, EASTERN), self.last)
        self.assertEqual(pick(self.matches, "next", NOW, EASTERN), self.next)
        self.assertIsNone(pick(self.matches, "live", NOW, EASTERN))

    def test_a_live_match_wins_everything_but_last_and_next(self):
        live = replace(
            self.next, state="in", kickoff=int(NOW - 1800), clock="31'", detail="31'"
        )
        matches = [each for each in self.matches if each.id != self.next.id] + [live]
        self.assertEqual(pick(matches, "auto", NOW, EASTERN), live)
        self.assertEqual(pick(matches, "live", NOW, EASTERN), live)
        self.assertEqual(pick(matches, "last", NOW, EASTERN), self.last)

    def test_a_match_today_beats_last_weekend(self):
        later_today = replace(self.next, kickoff=int(NOW + 3600))
        matches = [each for each in self.matches if each.id != self.next.id] + [
            later_today
        ]
        self.assertEqual(pick(matches, "auto", NOW, EASTERN), later_today)

    def test_an_old_result_gives_way_to_the_next_match(self):
        later = NOW + 15 * 86400
        upcoming = [
            each
            for each in self.matches
            if each.state == "pre" and each.kickoff >= later - 6 * 3600
        ]
        self.assertEqual(
            pick(self.matches, "auto", later, EASTERN),
            min(upcoming, key=lambda each: each.kickoff),
        )

    def test_postponed_games_are_not_results(self):
        postponed = replace(
            self.last, kickoff=int(NOW - 3600), completed=False, detail="Postponed"
        )
        self.assertEqual(pick([postponed, self.last], "last", NOW, EASTERN), self.last)


class FindTests(unittest.TestCase):
    def test_auto_finds_arsenals_draw_with_scorers_and_colors(self):
        match = with_sports(lambda sports: sports.find("Arsenal"))
        self.assertEqual(match.id, "401878753")
        self.assertEqual((match.home.score, match.away.score), (2, 2))
        self.assertEqual(len(match.events), 4)
        self.assertEqual((match.home.color, match.away.color), ("E20520", "99C5EA"))
        told = for_agent(match)
        self.assertEqual(told["winner"], "draw")
        self.assertEqual(
            told["events"][0],
            {
                "team": "Manchester City",
                "minute": "34'",
                "player": "E. Haaland",
                "kind": "goal",
            },
        )
        self.assertEqual(told["kickoff_utc"], "2026-11-29T16:30+00:00")

    def test_next_paints_colors_onto_the_schedule_match(self):
        match = with_sports(lambda sports: sports.find("Arsenal", "next"))
        self.assertEqual(match.state, "pre")
        self.assertEqual(match.away.short, "Arsenal")
        self.assertEqual(match.away.color, "E20520")
        self.assertEqual(match.home.color, "F42727")

    def test_live_when_nothing_is_on_is_a_plain_error(self):
        with self.assertRaises(SportsError) as caught:
            with_sports(lambda sports: sports.find("Arsenal", "live"))
        self.assertEqual(str(caught.exception), "Arsenal aren't playing right now")

    def test_an_unknown_team_is_a_plain_error(self):
        with self.assertRaises(SportsError) as caught:
            with_sports(lambda sports: sports.find("Qwxyz Rovers"))
        self.assertEqual(
            str(caught.exception), "I couldn't find a team called Qwxyz Rovers"
        )

    def test_teams_lists_are_fetched_once_per_league(self):
        seen = []

        def handler(request):
            seen.append(request.url.path)
            return espn(request)

        async def twice(sports):
            await sports.team("Arsenal")
            await sports.team("Barca")
            return sports

        with_sports(twice, handler)
        answered = [
            each
            for each in seen
            if each.removeprefix("/apis/site/v2/sports/").removesuffix("/teams")
            in TEAM_FILES
        ]
        self.assertEqual(len(answered), len(TEAM_FILES))
        self.assertEqual(len(set(answered)), len(TEAM_FILES))

    def test_scoreboard_and_standings_by_league_name(self):
        matches = with_sports(
            lambda sports: sports.scoreboard("Premier League", date(2026, 11, 29))
        )
        self.assertEqual(len(matches), 6)
        table = with_sports(lambda sports: sports.standings("EPL"))
        self.assertEqual(table.rows[0].color, "E20520")

    def test_an_empty_day_is_a_plain_error(self):
        def handler(request):
            if request.url.path.endswith("/scoreboard"):
                data = fixture("espn-eng1-scoreboard-20261201.json")
                data["events"] = []
                return httpx.Response(200, json=data)
            return espn(request)

        with self.assertRaises(SportsError) as caught:
            with_sports(
                lambda sports: sports.scoreboard("La Liga", date(2026, 12, 2)), handler
            )
        self.assertEqual(
            str(caught.exception),
            "There are no La Liga matches on Wednesday, December 2",
        )

    def test_espn_down_is_a_plain_error(self):
        with self.assertRaises(SportsError) as caught:
            with_sports(
                lambda sports: sports.find("Arsenal"),
                lambda request: httpx.Response(503),
            )
        self.assertEqual(str(caught.exception), "ESPN didn't answer")


JSON = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False)
    | st.text(max_size=10),
    lambda inner: (
        st.lists(inner, max_size=4)
        | st.dictionaries(st.text(max_size=10), inner, max_size=4)
    ),
    max_leaves=25,
)


@st.composite
def damaged(draw, name: str):
    data = copy.deepcopy(fixture(name))
    for _ in range(draw(st.integers(1, 6))):
        node = data
        for _ in range(draw(st.integers(0, 7))):
            if isinstance(node, dict) and node:
                key = draw(st.sampled_from(sorted(node)))
                if not isinstance(node[key], dict | list):
                    break
                node = node[key]
            elif isinstance(node, list) and node:
                child = node[draw(st.integers(0, len(node) - 1))]
                if not isinstance(child, dict | list):
                    break
                node = child
            else:
                break
        if isinstance(node, dict) and node:
            key = draw(st.sampled_from(sorted(node)))
            if draw(st.booleans()):
                del node[key]
            else:
                node[key] = draw(JSON)
        elif isinstance(node, list) and node:
            node[draw(st.integers(0, len(node) - 1))] = draw(JSON)
    return data


def only_sports_errors(call) -> None:
    try:
        call()
    except SportsError:
        pass


class MalformedProperties(unittest.TestCase):
    @settings(max_examples=300, deadline=None)
    @given(JSON)
    def test_any_json_raises_nothing_but_sports_error(self, data):
        only_sports_errors(lambda: scoreboard_from(data, EPL, NOW))
        only_sports_errors(lambda: schedule_from(data, EPL, NOW))
        only_sports_errors(lambda: teams_from(data, EPL))
        only_sports_errors(lambda: standings_from(data, EPL, {}))
        only_sports_errors(
            lambda: match_from(data, "eng.1", "Premier League", "soccer", NOW)
        )

    @settings(
        max_examples=150,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )
    @given(damaged("espn-eng1-scoreboard-20261129.json"))
    def test_a_damaged_scoreboard_raises_nothing_but_sports_error(self, data):
        def parse():
            for match in scoreboard_from(data, EPL, NOW):
                for_agent(match)

        only_sports_errors(parse)

    @settings(
        max_examples=100,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )
    @given(damaged("espn-arsenal-results.json"))
    def test_a_damaged_schedule_raises_nothing_but_sports_error(self, data):
        only_sports_errors(lambda: schedule_from(data, EPL, NOW))

    @settings(
        max_examples=100,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )
    @given(damaged("espn-eng1-standings.json"))
    def test_damaged_standings_raise_nothing_but_sports_error(self, data):
        def parse():
            standings_for_agent(standings_from(data, EPL, {}))

        only_sports_errors(parse)

    @settings(
        max_examples=100,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )
    @given(damaged("espn-eng1-teams.json"))
    def test_a_damaged_team_list_raises_nothing_but_sports_error(self, data):
        only_sports_errors(lambda: teams_from(data, EPL))


if __name__ == "__main__":
    unittest.main()
