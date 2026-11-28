import re
import unittest

from slate.device import TextRequest
from slate.plain_text import SpeechStream, for_display, for_screen, for_speech
from slate.voice.reply import Sentences

EIFFEL = (
    "The Eiffel Tower opened in 1889. ([toureiffel.paris](https://www.toureiffel.paris"
    "/en/news/events/eiffel-tower-turns-120?utm_source=openai))\nFirst, I searched the "
    "web for the Eiffel Tower’s opening year, then examined results from its "
    "official website, found a result stating that it opened to the public on May 15, "
    "1889, and compared that with another official result identifying March 31, 1889, "
    "as its inauguration date, confirming the same year for both events. "
    "([toureiffel.paris](https://www.toureiffel.paris/en/news/events/eiffel-tower-"
    "turns-120?utm_source=openai))\nI am very sure because the Eiffel Tower’s own "
    "website directly confirms the year. ([toureiffel.paris](https://www.toureiffel."
    "paris/en/news/events/eiffel-tower-turns-120?utm_source=openai))"
)
EIFFEL_SPOKEN = (
    "The Eiffel Tower opened in 1889.\nFirst, I searched the web for the Eiffel "
    "Tower’s opening year, then examined results from its official website, found "
    "a result stating that it opened to the public on May 15, 1889, and compared that "
    "with another official result identifying March 31, 1889, as its inauguration "
    "date, confirming the same year for both events.\nI am very sure because the "
    "Eiffel Tower’s own website directly confirms the year."
)
IPO = (
    "Anthropic’s IPO price was $83 a share, and it opened today at $111.50 under "
    "Nasdaq ticker ANT. The latest timestamped market quote I verified was $95.17 at "
    "2:02 p.m. Eastern—above the offering price, but below its opening trade. "
    "([anthropic.com](https://www.anthropic.com/news/anthropic-prices-initial-public-"
    "offering?utm_source=openai), [reuters.com](https://www.reuters.com/markets/deals"
    "/anthropic-ipo-2026-11-20/))"
)
TOOL_TURN = (
    "The 25th prime number is **97**. Executed Python output: "
    "`The 25th prime number is 97.`"
)
BROWSER_TURN = (
    '1. Product: OLED Breakout Board - 16-bit Color 1.5" w/microSD holder - EYESPI '
    "Connector. Listed price: $39.95. Currently out of stock.\n\n2. Repository: "
    "adafruit/Adafruit-SSD1351-library (https://github.com/adafruit/Adafruit-SSD1351-"
    "library). Latest release: 1.3.3, published July 8, 2025."
)
ROUTINE = (
    "Here’s the five-minute version. Move gently, breathe normally, and don’t "
    "push into pain.\n\n0:00–0:30 — March in place and roll your shoulders.\n\n"
    "0:30–1:00 — Gently tilt your head toward each shoulder."
)
ONE_LINE_SEARCH = (
    "The Eiffel Tower opened in 1889. ([toureiffel.paris](https://www.toureiffel."
    "paris/en/news/events/eiffel-tower-turns-120?utm_source=openai)) First, I "
    "searched the web. ([toureiffel.paris](https://www.toureiffel.paris/en/news/"
    "history-and-culture/133-years-and-1083-feet?utm_source=openai)) I am very "
    "confident that 1889 is correct."
)
CHAT = "Pretty good—glad to hear from you. How’s your day been?"
MARKDOWN = (
    "## Quick dinners\n\n"
    "| Dish | Minutes |\n|---|---:|\n| Tacos | 10 |\n| Fried rice | 12 |\n\n"
    "- **Black bean tacos** \U0001f32e\n- *Egg fried rice*\n* [ ] Pasta with pesto\n\n"
    "> Tip: use precooked rice.\n\n"
    "```python\nprint('dinner')\n```\n"
    "See [the recipe](https://example.com/recipes/tacos_(easy)) or "
    "https://www.budgetbytes.com/fried-rice/. Here is the list: "
    "https://github.com/slate/dinners\nDone \U0001f389! 2*3 = 6 & 5–10 min → easy."
)
SHAPES = [
    EIFFEL,
    ONE_LINE_SEARCH,
    IPO,
    TOOL_TURN,
    BROWSER_TURN,
    ROUTINE,
    CHAT,
    MARKDOWN,
]
MARKUP = re.compile(r"https?://|www\.|\]\(|\*|`|^#|^\s*[-+•]\s|\||utm_", re.M)


def streamed(text: str, cuts: list[int]) -> str:
    stream = SpeechStream()
    pieces = []
    for start, end in zip([0, *cuts], [*cuts, len(text)], strict=True):
        pieces.append(stream.feed(text[start:end]))
    pieces.append(stream.feed("", final=True))
    return "".join(pieces)


class SpeechTests(unittest.TestCase):
    def test_search_answer_keeps_every_sentence_and_drops_every_citation(self):
        self.assertEqual(for_speech(EIFFEL), EIFFEL_SPOKEN)

    def test_citations_between_sentences_on_one_line_keep_the_spaces(self):
        expected = (
            "The Eiffel Tower opened in 1889. First, I searched the web. "
            "I am very confident that 1889 is correct."
        )
        self.assertEqual(for_speech(ONE_LINE_SEARCH), expected)
        self.assertEqual(for_display(ONE_LINE_SEARCH), expected)
        self.assertEqual(for_speech("It is 97 ([x.com](https://x.com))."), "It is 97.")
        self.assertEqual(for_speech("Yes. ([x.com](https://x.com))."), "Yes.")
        self.assertEqual(
            for_speech("Paris ([x.com](https://x.com))is big."), "Paris is big."
        )

    def test_several_citations_in_one_parenthesis_disappear(self):
        spoken = for_speech(IPO)
        self.assertTrue(spoken.endswith("but below its opening trade."))
        self.assertNotIn("reuters", spoken)
        self.assertNotIn("anthropic.com", spoken)

    def test_tool_answer_loses_bold_and_code_marks(self):
        self.assertEqual(
            for_speech(TOOL_TURN),
            "The 25th prime number is 97. Executed Python output: "
            "The 25th prime number is 97.",
        )

    def test_numbered_list_and_parenthesized_url_are_spoken_as_sentences(self):
        self.assertEqual(
            for_speech(BROWSER_TURN),
            'Product: OLED Breakout Board - 16-bit Color 1.5" w/microSD holder - '
            "EYESPI Connector. Listed price: $39.95. Currently out of stock.\n"
            "Repository: adafruit/Adafruit-SSD1351-library. Latest release: 1.3.3, "
            "published July 8, 2025.",
        )

    def test_time_ranges_are_read_as_ranges(self):
        self.assertIn("0:00 to 0:30 — March in place", for_speech(ROUTINE))

    def test_plain_chat_is_untouched(self):
        self.assertEqual(for_speech(CHAT), CHAT)

    def test_markdown_structure_becomes_spoken_sentences(self):
        self.assertEqual(
            for_speech(MARKDOWN).split("\n"),
            [
                "Quick dinners.",
                "Dish, Minutes.",
                "Tacos, 10.",
                "Fried rice, 12.",
                "Black bean tacos.",
                "Egg fried rice.",
                "Pasta with pesto.",
                "Tip: use precooked rice.",
                "See the recipe or budgetbytes.com. Here is the list: github.com.",
                "Done! 2 times 3 = 6 and 5 to 10 min to easy.",
            ],
        )

    def test_nothing_spoken_is_markup(self):
        for text in SHAPES:
            with self.subTest(text=text[:40]):
                self.assertIsNone(MARKUP.search(for_speech(text)))

    def test_a_reply_that_is_only_a_citation_says_the_site(self):
        self.assertEqual(
            for_speech("([toureiffel.paris](https://www.toureiffel.paris/en))"),
            "toureiffel.paris.",
        )
        self.assertEqual(for_speech("https://github.com/slate/dinners"), "github.com.")

    def test_link_labels_are_kept_and_domain_labels_become_the_site(self):
        self.assertEqual(
            for_speech("Read [the guide](https://x.dev/guide) today."),
            "Read the guide today.",
        )
        self.assertEqual(
            for_speech("Per [www.nasa.gov](https://www.nasa.gov/a), yes."),
            "Per nasa.gov, yes.",
        )
        self.assertEqual(for_speech("It is 97 [1](https://x.dev/a)."), "It is 97.")

    def test_footnotes_html_and_emoji_sequences_go(self):
        self.assertEqual(
            for_speech(
                "Done‍\U0001f469‍\U0001f4bb️ [1] &amp; tested<br>"
                "【4†source】 ok \U0001f44d\U0001f3fd"
            ),
            "Done and tested ok.",
        )

    def test_normalizing_twice_changes_nothing(self):
        for text in SHAPES:
            with self.subTest(text=text[:40]):
                once = for_speech(text)
                self.assertEqual(for_speech(once), once)


class StreamTests(unittest.TestCase):
    def test_every_single_split_point_speaks_the_same_text(self):
        for text in SHAPES:
            whole = for_speech(text)
            for cut in range(1, len(text)):
                with self.subTest(text=text[:30], cut=cut):
                    self.assertEqual(streamed(text, [cut]), whole)

    def test_fixed_width_deltas_speak_the_same_text(self):
        for text in SHAPES:
            whole = for_speech(text)
            for width in (1, 2, 3, 5, 8, 13, 21):
                cuts = list(range(width, len(text), width))
                with self.subTest(text=text[:30], width=width):
                    self.assertEqual(streamed(text, cuts), whole)

    def test_a_link_split_across_deltas_is_never_half_spoken(self):
        stream = SpeechStream()
        deltas = [
            "The Eiffel Tower opened in 1889. ([toureiffel",
            ".paris](https://www.toureiffel.paris/en/news/eve",
            "nts?utm_source=openai))\nI am very sure",
            ".",
        ]
        released = []
        for delta in deltas:
            released.append(stream.feed(delta))
            self.assertIsNone(MARKUP.search("".join(released)))
            self.assertNotIn("toureiffel", "".join(released))
        released.append(stream.feed("", final=True))
        self.assertEqual(
            released,
            [
                "The Eiffel Tower opened in 1889.",
                "",
                "\nI am very",
                "",
                " sure.",
            ],
        )

    def test_a_split_url_is_held_until_it_is_whole(self):
        stream = SpeechStream()
        self.assertEqual(stream.feed("Docs live at https://docs.exa"), "Docs live at")
        self.assertEqual(stream.feed("mple.com/a/b?utm_source=openai"), "")
        self.assertEqual(stream.feed(" for now."), " docs.example.com for")
        self.assertEqual(stream.feed("", final=True), " now.")

    def test_split_bold_and_table_rows_never_leak_marks(self):
        stream = SpeechStream()
        released = "".join(
            stream.feed(delta)
            for delta in ["It is *", "*9", "7** now.\n| a ", "| b |\n|--", "-|---|\n"]
        )
        released += stream.feed("", final=True)
        self.assertEqual(released, "It is 97 now.\na, b.")

    def test_sentences_from_the_stream_are_clean_and_complete(self):
        stream = SpeechStream()
        sentences = Sentences()
        pieces = []
        for start in range(0, len(EIFFEL), 7):
            pieces += sentences.feed(stream.feed(EIFFEL[start : start + 7]))
        pieces += sentences.feed(stream.feed("", final=True), final=True)
        self.assertEqual(pieces[0], "The Eiffel Tower opened in 1889.")
        self.assertEqual(" ".join(pieces), EIFFEL_SPOKEN.replace("\n", " "))
        self.assertTrue(all(MARKUP.search(piece) is None for piece in pieces))


class DisplayTests(unittest.TestCase):
    def test_search_answer_shows_without_citations(self):
        self.assertEqual(for_display(EIFFEL), EIFFEL_SPOKEN)

    def test_lists_keep_their_markers_and_paragraphs(self):
        self.assertEqual(
            for_display(BROWSER_TURN),
            '1. Product: OLED Breakout Board - 16-bit Color 1.5" w/microSD holder - '
            "EYESPI Connector. Listed price: $39.95. Currently out of stock.\n\n"
            "2. Repository: adafruit/Adafruit-SSD1351-library. Latest release: 1.3.3, "
            "published July 8, 2025.",
        )

    def test_markdown_becomes_readable_plain_text(self):
        self.assertEqual(
            for_display(MARKDOWN).split("\n"),
            [
                "Quick dinners",
                "",
                "Dish | Minutes",
                "Tacos | 10",
                "Fried rice | 12",
                "",
                "- Black bean tacos",
                "- Egg fried rice",
                "- Pasta with pesto",
                "",
                "Tip: use precooked rice.",
                "",
                "print('dinner')",
                "See the recipe or budgetbytes.com. Here is the list: github.com",
                "Done! 2*3 = 6 & 5–10 min → easy.",
            ],
        )

    def test_the_screen_only_separator_is_kept(self):
        self.assertEqual(
            for_display("Here it is.\n---\n0:00–1:00 — Walk in place."),
            "Here it is.\n---\n0:00–1:00 — Walk in place.",
        )

    def test_partial_text_hides_an_unfinished_link(self):
        self.assertEqual(
            for_display("In 1889. ([toureiffel.paris](https://www.tou", final=False),
            "In 1889.",
        )


class ScreenTests(unittest.TestCase):
    def test_screen_text_is_folded_to_the_oled_font(self):
        self.assertEqual(for_screen("**Paris** — 1889 \U0001f5fc"), "Paris - 1889")
        self.assertEqual(for_screen("It’s 5–10 min…"), "It's 5-10 min...")
        self.assertEqual(
            for_screen("See [the site](https://www.toureiffel.paris/en?utm=1)"),
            "See the site",
        )
        self.assertEqual(
            for_screen("https://github.com/adafruit/Adafruit-SSD1351-library"),
            "github.com",
        )

    def test_device_text_request_cleans_before_it_validates(self):
        self.assertEqual(TextRequest(text="**Done** ✅").text, "Done")
        self.assertEqual(TextRequest(text="").text, "")

    def test_text_that_would_vanish_is_still_rejected(self):
        for value in ("☃", "\n", "two\nlines", "é"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                TextRequest(text=value)


if __name__ == "__main__":
    unittest.main()
