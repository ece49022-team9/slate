import os
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.device import SCREEN_TEXT_MAX
from slate.screen.cards import verdict
from slate.screen.compose import compose, schedule_card, task_card

TURN = "t" * 32
ZONE = ZoneInfo("America/Indiana/Indianapolis")
NOON = datetime(2026, 12, 1, 12, 0, tzinfo=ZONE).timestamp()


class AnswerBlocks(unittest.TestCase):
    def test_a_value_becomes_an_answer_card(self):
        shown = compose(
            TURN,
            "\nvalue: $17.20\nlabel: 20% tip on $86\nsub: $103.20 total\n",
        )
        self.assertEqual(shown.card["kind"], "answer")
        self.assertEqual(shown.card["turn_id"], TURN)
        self.assertEqual(
            shown.card["data"],
            {"value": "$17.20", "label": "20% tip on $86", "sub": "$103.20 total"},
        )
        self.assertTrue(shown.structured)
        self.assertEqual(verdict(shown.card), "show")

    def test_keys_are_case_blind_and_first_wins(self):
        shown = compose(TURN, "Value: 391\nVALUE: 392\nTitle: 17 times 23")
        self.assertEqual(shown.card["data"], {"value": "391", "title": "17 times 23"})

    def test_degree_signs_and_smart_quotes_become_ascii(self):
        shown = compose(TURN, "value: 98.6°F\nlabel: 37°C in “F”")
        self.assertEqual(shown.card["data"]["value"], "98.6F")
        self.assertEqual(shown.card["data"]["label"], '37C in "F"')

    def test_long_fields_are_cut_at_a_word(self):
        shown = compose(
            TURN,
            "value: 8,849 m\nlabel: Height of the tallest mountain on Earth\n"
            "title: " + "word " * 30,
        )
        data = shown.card["data"]
        self.assertLessEqual(len(data["label"]), 24)
        self.assertFalse(data["label"].endswith(" "))
        self.assertEqual(data["label"], "Height of the tallest")
        self.assertLessEqual(len(data["title"]), 48)
        self.assertEqual(verdict(shown.card), "show")

    def test_a_value_too_long_for_the_big_digits_becomes_a_note(self):
        shown = compose(TURN, "value: 122.4 million\nlabel: Japan population")
        self.assertIsNone(shown.card)
        self.assertEqual(shown.detail, "Japan population: 122.4 million")

    def test_a_note_is_fitted_to_the_note_card(self):
        shown = compose(TURN, "note: Saved: gate code 4512")
        self.assertIsNone(shown.card)
        self.assertEqual(shown.detail, "Saved: gate code 4512")
        long = compose(TURN, "note: " + "necessary " * 10)
        self.assertLessEqual(len(long.detail), SCREEN_TEXT_MAX)

    def test_old_prose_after_the_marker_becomes_an_unstructured_note(self):
        shown = compose(TURN, "Whisk oil and vinegar three to one.")
        self.assertEqual(shown.detail, "Whisk oil and vinegar three to one.")
        self.assertFalse(shown.structured)

    def test_nothing_after_the_marker_shows_nothing(self):
        shown = compose(TURN, "\n\n")
        self.assertIsNone(shown.card)
        self.assertIsNone(shown.detail)


class ListBlocks(unittest.TestCase):
    def test_items_become_a_list_card(self):
        shown = compose(
            TURN,
            "label: Pancakes for 2\n- 1.5 cups | Flour | with 1 tbsp sugar\n"
            "- 1 cup | Milk\n- 1 | Egg\n",
        )
        self.assertEqual(shown.card["kind"], "list")
        self.assertEqual(
            shown.card["data"],
            {
                "label": "Pancakes for 2",
                "items": [
                    {"lead": "1.5 cups", "title": "Flour", "sub": "with 1 tbsp sugar"},
                    {"lead": "1 cup", "title": "Milk"},
                    {"lead": "1", "title": "Egg"},
                ],
            },
        )

    def test_two_parts_are_a_title_and_a_sub(self):
        shown = compose(TURN, "- Jupiter | 139,820 km wide\n- Saturn")
        self.assertEqual(
            shown.card["data"]["items"],
            [{"title": "Jupiter", "sub": "139,820 km wide"}, {"title": "Saturn"}],
        )

    def test_numbered_lines_and_bullets_count_as_items(self):
        shown = compose(TURN, "1. Boil water\n2) Add eggs\n• Cool them")
        titles = [entry["title"] for entry in shown.card["data"]["items"]]
        self.assertEqual(titles, ["Boil water", "Add eggs", "Cool them"])

    def test_only_three_items_fit(self):
        shown = compose(TURN, "\n".join(f"- Step {n}" for n in range(1, 7)))
        self.assertEqual(len(shown.card["data"]["items"]), 3)

    def test_two_parts_starting_with_a_short_number_are_a_lead_and_title(self):
        shown = compose(TURN, "- Step 1 | Boil water\n- 5:00 PM | Call Mom")
        self.assertEqual(
            shown.card["data"]["items"],
            [
                {"lead": "Step 1", "title": "Boil water"},
                {"lead": "5:00 PM", "title": "Call Mom"},
            ],
        )

    def test_a_lead_too_long_joins_the_title(self):
        shown = compose(TURN, "- 2 tablespoons | Olive oil | for the dressing")
        self.assertEqual(
            shown.card["data"]["items"],
            [{"title": "2 tablespoons Olive oil", "sub": "for the dressing"}],
        )
        two = compose(TURN, "- 2 tablespoons | Olive oil")
        self.assertEqual(
            two.card["data"]["items"], [{"title": "2 tablespoons", "sub": "Olive oil"}]
        )

    def test_an_item_with_nothing_to_show_is_skipped_not_the_whole_list(self):
        shown = compose(TURN, "- 3 | |\n- Jupiter\n- |  | ")
        self.assertEqual(shown.card["data"]["items"], [{"title": "Jupiter"}])

    def test_the_reply_text_gets_a_readable_copy_of_the_card(self):
        listed = compose(TURN, "label: Pancakes\n- 1 cup | Flour | sifted\n- Milk")
        self.assertEqual(listed.text, "Pancakes\n1 cup Flour, sifted\nMilk")
        answered = compose(TURN, "value: 391\nlabel: 17 x 23\nsub: exact")
        self.assertEqual(answered.text, "17 x 23: 391, exact")
        self.assertEqual(compose(TURN, "note: Saved: oat milk").text, "Saved: oat milk")

    def test_items_win_over_a_value(self):
        shown = compose(TURN, "value: 3\n- Jupiter\n- Saturn")
        self.assertEqual(shown.card["kind"], "list")


class ScheduleCards(unittest.TestCase):
    def setUp(self):
        self.zone = os.environ.get("SLATE_TIME_ZONE")
        os.environ["SLATE_TIME_ZONE"] = "America/Indiana/Indianapolis"

    def tearDown(self):
        if self.zone is None:
            os.environ.pop("SLATE_TIME_ZONE", None)
        else:
            os.environ["SLATE_TIME_ZONE"] = self.zone

    def test_a_short_wait_is_a_timer(self):
        card = schedule_card(TURN, "Tea timer", NOON + 180, NOON, None)
        self.assertEqual(card["kind"], "timer")
        self.assertEqual(
            card["data"],
            {
                "label": "Tea timer",
                "total_s": 180,
                "remaining_s": 180,
                "rings_at": "12:03 PM",
            },
        )

    def test_a_named_timer_counts_down_for_hours(self):
        card = schedule_card(TURN, "Two hour timer", NOON + 7200, NOON, None)
        self.assertEqual(card["kind"], "timer")

    def test_a_later_reminder_shows_its_time_and_day(self):
        card = schedule_card(TURN, "Call Mom", NOON + 5 * 3600, NOON, None)
        self.assertEqual(card["kind"], "answer")
        self.assertEqual(
            card["data"],
            {
                "label": "Reminder set",
                "value": "5:00 PM",
                "sub": "Today",
                "title": "Call Mom",
            },
        )
        tomorrow = schedule_card(TURN, "Submit homework", NOON + 21 * 3600, NOON, None)
        self.assertEqual(tomorrow["data"]["value"], "9:00 AM")
        self.assertEqual(tomorrow["data"]["sub"], "Tomorrow")
        later = schedule_card(TURN, "Dentist", NOON + 4 * 86400, NOON, None)
        self.assertEqual(later["data"]["sub"], "Sat Dec 5")

    def test_a_slates_home_zone_wins_over_the_service_zone(self):
        card = schedule_card(
            TURN, "Call Mom", NOON + 5 * 3600, NOON, None, "America/Los_Angeles"
        )
        self.assertEqual(card["data"]["value"], "2:00 PM")
        task = task_card(TURN, "task-1", "Headphones", NOON, "Asia/Kolkata")
        self.assertEqual(task["data"]["since"], "10:30 PM")

    def test_a_repeating_job_says_how_often(self):
        card = schedule_card(TURN, "Stretch", NOON + 600, NOON, 3600)
        self.assertEqual(card["kind"], "answer")
        self.assertEqual(card["data"]["label"], "Repeating reminder")
        self.assertEqual(card["data"]["sub"], "Every hour")

    def test_a_real_task_id_keeps_its_unique_digest(self):
        task_id = "t" + "0123456789abcdef" * 2
        card = task_card(TURN, task_id, "Headphones", NOON)
        self.assertEqual(card["data"]["task_id"], task_id[1:])
        self.assertEqual(card["ttl_s"], 1800)

    def test_a_background_task_card(self):
        card = task_card(TURN, "task-1", "Find the best headphones", NOON)
        self.assertEqual(card["kind"], "task")
        self.assertEqual(
            card["data"],
            {
                "task_id": "task-1",
                "title": "Find the best headphones",
                "since": "12:00 PM",
            },
        )


blocks = st.lists(
    st.one_of(
        st.tuples(
            st.sampled_from(["value", "label", "sub", "title", "source", "note"]),
            st.text(max_size=80),
        ).map(lambda pair: f"{pair[0]}: {pair[1]}"),
        st.lists(st.text(max_size=40), min_size=1, max_size=4).map(
            lambda parts: "- " + " | ".join(parts)
        ),
        st.text(max_size=80),
    ),
    max_size=8,
).map("\n".join)


class AnyBlock(unittest.TestCase):
    @settings(max_examples=400, deadline=None)
    @given(blocks)
    def test_whatever_the_agent_writes_the_device_accepts_it(self, block):
        shown = compose(TURN, block)
        if shown.card is not None:
            self.assertEqual(verdict(shown.card), "show")
            self.assertIsNone(shown.detail)
        if shown.detail is not None:
            self.assertLessEqual(len(shown.detail), SCREEN_TEXT_MAX)
            self.assertTrue(all(" " <= c <= "~" for c in shown.detail))

    @settings(max_examples=200, deadline=None)
    @given(
        st.text(min_size=1, max_size=200),
        st.integers(1, 30 * 86400),
        st.one_of(st.none(), st.integers(60, 7 * 86400)),
    )
    def test_every_schedule_card_passes_the_device_check(self, title, wait, every):
        card = schedule_card(TURN, title, NOON + wait, NOON, every)
        if card is not None:
            self.assertEqual(verdict(card), "show")


if __name__ == "__main__":
    unittest.main()
