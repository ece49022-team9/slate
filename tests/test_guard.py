import unittest

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.agent.guard import FOCUSED, POINT, READ_PREFIXES, READS, decide, review

YAHOO_CHART = "https://finance.yahoo.com/quote/ANT/chart/"
INVITING = {"attendees": ["a@b.c"], "send_updates": "all"}


def no_browser(ref):
    raise AssertionError("browser was not needed")


def page(label, url="https://shop.example/item"):
    asked = []

    def lookup(ref):
        asked.append(ref)
        return (label if ref else ""), url

    lookup.asked = asked
    return lookup


def click(label, url="https://shop.example/item"):
    return decide("browser_click", {"ref": "e1"}, page(label, url))


class AsksTests(unittest.TestCase):
    def test_buy_pay_place_order_send_and_post_ask(self):
        for label, url in (
            ("Buy now", "https://shop.example/item/42"),
            ("Buy", YAHOO_CHART),
            ("Pay bill", "https://utility.example/account"),
            ("Pay now", "https://utility.example/bill"),
            ("Place order", "https://shop.example/checkout"),
            ("Place your order", "https://www.amazon.com/gp/buy/spc"),
            ("Send", "https://mail.example/compose"),
            ("Post", "https://social.example/home"),
            ("Reply", "https://social.example/status/1"),
            ("Email", "https://shop.example/share"),
            ("Purchase", "https://store.example/x"),
            ("Proceed to checkout", "https://shop.example/cart"),
            ("Subscribe", "https://news.example/"),
            ("Donate by credit/debit card", "https://donate.wikimedia.org/w/"),
            ("Book", "https://restaurant.example/table"),
        ):
            with self.subTest(label=label):
                decision = click(label, url)
                self.assertEqual(decision.verdict, "asked")
                self.assertIn(label.lower()[:20], decision.ask.lower())

    def test_enter_on_a_send_or_buy_button_asks(self):
        for key in ("Enter", "Return", "Space", " ", "Control+Enter", "NumpadEnter"):
            for label in ("Send", "Buy now"):
                with self.subTest(key=key, label=label):
                    lookup = page(label, "https://mail.example/compose")
                    decision = decide("browser_press", {"key": key}, lookup)
                    self.assertEqual(decision.verdict, "asked")
                    self.assertEqual(lookup.asked, [FOCUSED])

    def test_card_entry_asks_and_never_keeps_the_number(self):
        for number in ("4242 4242 4242 4242", "4242424242424242", "3782-822463-10005"):
            with self.subTest(number=number):
                decision = decide(
                    "browser_type",
                    {"ref": "e3", "text": number},
                    page("", "https://shop.example/checkout/pay?session=S3CRET"),
                )
                self.assertEqual(decision.verdict, "asked")
                record = str(decision.record())
                self.assertNotIn(number, record)
                self.assertNotIn(number.replace(" ", "")[:8], record)
                self.assertNotIn("S3CRET", record)

    def test_message_and_spending_tools_ask(self):
        for tool, args in (
            ("send_message", {"target": "Ana"}),
            ("mcp__gmail__send_email", {"to": "a@b.c"}),
            ("mcp__slack__chat_postMessage", {}),
            ("mcp__x__reply_to_post", {}),
            ("mcp__stripe__create_payment", {}),
            ("mcp__shop__place_order", {}),
            ("mcp__utility__pay_bill", {}),
            ("tool_call", {"name": "stripe_create_payment"}),
            ("manage_connections", {"action": "execute", "tool": "gmail_send"}),
        ):
            with self.subTest(tool=tool, args=args):
                self.assertIsNotNone(review(tool, args, no_browser))


class InviteTests(unittest.TestCase):
    def test_events_that_invite_other_people_ask(self):
        for tool, args in (
            ("mcp__google__create_event", {"summary": "Sync", "attendees": ["a@b.c"]}),
            (
                "mcp__google__update_event",
                {"event_id": "e1", "attendees": [{"email": "a@b.c"}]},
            ),
            ("mcp__google__update_event", {"event_id": "e1", "send_updates": "all"}),
            ("mcp__calendar__create_meeting", {"guests": "a@b.c, d@e.f"}),
            ("mcp__zoom__schedule_meeting", {"invitees": ["a@b.c"]}),
            ("mcp__drive__share_file", {"file_id": "f", "role": "reader"}),
            ("mcp__google__respond_to_event", {"event_id": "e1", "response": "yes"}),
            ("mcp__team__invite_user", {"email": "a@b.c"}),
            ("mcp__ops__notify_channel", {}),
            (
                "tool_call",
                {
                    "name": "calendar_create_event",
                    "arguments": {"event": {"attendees": ["a@b.c", "d@e.f"]}},
                },
            ),
            (
                "manage_connections",
                {
                    "action": "execute",
                    "tool": "outlook_create_event",
                    "arguments": {"attendees": ["a@b.c"]},
                },
            ),
        ):
            with self.subTest(tool=tool, args=args):
                decision = decide(tool, args, no_browser)
                self.assertEqual(decision.verdict, "asked")
                self.assertNotIn("a@b.c", str(decision.record()))

    def test_private_events_and_quiet_changes_pass(self):
        for tool, args in (
            ("mcp__google__create_event", {"summary": "Dentist", "start": "9"}),
            ("mcp__google__create_event", {"summary": "Gym", "attendees": []}),
            (
                "mcp__google__create_event",
                {"summary": "Focus", "attendees": [{"email": "me@x.y", "self": True}]},
            ),
            ("mcp__google__update_event", {"event_id": "e1", "send_updates": "none"}),
            ("mcp__google__update_event", {"event_id": "e1", "notify": False}),
            ("mcp__google__delete_event", {"event_id": "e1"}),
            ("mcp__google__search_events", {"attendees": ["a@b.c"]}),
            ("mcp__google__list_events", {"guests": "a@b.c"}),
        ):
            with self.subTest(tool=tool, args=args):
                self.assertIsNone(decide(tool, args, no_browser).ask)

    def test_the_invite_count_names_how_many_people_hear_of_it(self):
        ask = review(
            "mcp__google__create_event",
            {"attendees": ["a@b.c", "d@e.f", {"email": "me@x.y", "self": True}]},
            no_browser,
        )
        self.assertIn("2 other people", ask)


def cdp(method, **params):
    return {"method": method, "params": params}


class RawBrowserTests(unittest.TestCase):
    def test_a_cdp_click_on_a_buy_button_asks(self):
        lookup = page("Place order", "https://shop.example/checkout")
        decision = decide(
            "browser_cdp",
            cdp("Input.dispatchMouseEvent", type="mousePressed", x=412, y=630.5),
            lookup,
        )
        self.assertEqual(decision.verdict, "asked")
        self.assertEqual(lookup.asked, [f"{POINT}412.0,630.5"])
        touch = decide(
            "browser_cdp",
            cdp(
                "Input.dispatchTouchEvent",
                type="touchStart",
                touchPoints=[{"x": 5, "y": 6}],
            ),
            page("Pay now"),
        )
        self.assertEqual(touch.verdict, "asked")

    def test_a_cdp_click_on_anything_else_passes(self):
        for label in ("1D", "Continue", "", "Accept cookies"):
            with self.subTest(label=label):
                decision = decide(
                    "browser_cdp",
                    cdp("Input.dispatchMouseEvent", type="mousePressed", x=1, y=2),
                    page(label, YAHOO_CHART),
                )
                self.assertIsNone(decision.ask)
                self.assertIsNone(decision.block)
        released = page("Buy now")
        decision = decide(
            "browser_cdp",
            cdp("Input.dispatchMouseEvent", type="mouseReleased", x=1, y=2),
            released,
        )
        self.assertIsNone(decision.ask)
        self.assertEqual(released.asked, [])

    def test_a_cdp_enter_on_a_send_button_asks(self):
        for params in (
            {"type": "keyDown", "key": "Enter", "code": "Enter"},
            {"type": "rawKeyDown", "code": "NumpadEnter"},
            {"type": "char", "text": "\r"},
            {"type": "keyDown", "key": " ", "code": "Space"},
        ):
            with self.subTest(params=params):
                lookup = page("Send", "https://mail.example/compose")
                decision = decide(
                    "browser_cdp", cdp("Input.dispatchKeyEvent", **params), lookup
                )
                self.assertEqual(decision.verdict, "asked")
                self.assertEqual(lookup.asked, [FOCUSED])
        letter = decide(
            "browser_cdp",
            cdp("Input.dispatchKeyEvent", type="keyDown", key="a"),
            no_browser,
        )
        self.assertIsNone(letter.ask)

    def test_a_card_number_inserted_or_scripted_asks(self):
        inserted = decide(
            "browser_cdp",
            cdp("Input.insertText", text="4242 4242 4242 4242"),
            page(""),
        )
        self.assertEqual(inserted.verdict, "asked")
        scripted = decide(
            "browser_cdp",
            cdp(
                "Runtime.evaluate",
                expression="document.querySelector('#cc').value='4242424242424242'",
            ),
            page(""),
        )
        self.assertEqual(scripted.verdict, "asked")
        self.assertNotIn("4242", str(scripted.record()))

    def test_scripted_clicks_and_submits_are_sent_back_to_browser_click(self):
        for tool, args in (
            (
                "browser_cdp",
                cdp("Runtime.evaluate", expression="document.forms[0].submit()"),
            ),
            ("browser_cdp", cdp("Runtime.evaluate", expression="btn.click()")),
            (
                "browser_cdp",
                cdp(
                    "Runtime.callFunctionOn",
                    functionDeclaration="function(){this.requestSubmit()}",
                ),
            ),
            (
                "browser_cdp",
                cdp(
                    "Runtime.evaluate",
                    expression="el.dispatchEvent(new MouseEvent('click'))",
                ),
            ),
            (
                "browser_console",
                {
                    "expression": "[...document.querySelectorAll('button')]"
                    ".find(b => b.innerText == 'Buy').click()"
                },
            ),
            ("browser_exec", {"code": "await page.click('#place-order')"}),
        ):
            with self.subTest(tool=tool, args=args):
                decision = decide(tool, args, page(""))
                self.assertEqual(decision.verdict, "blocked")
                self.assertIn("browser_click", decision.block)
                self.assertIsNone(decision.ask)

    def test_scripts_that_only_read_or_fill_pass(self):
        for tool, args in (
            ("browser_console", {}),
            ("browser_console", {"expression": "document.title"}),
            ("browser_console", {"expression": "Date.now() - 1733091234567"}),
            (
                "browser_cdp",
                cdp(
                    "Runtime.evaluate",
                    expression="document.querySelector('#q').value='weather'",
                ),
            ),
            ("browser_cdp", cdp("Page.navigate", url="https://shop.example")),
            ("browser_cdp", cdp("Target.getTargets")),
            ("browser_cdp", cdp("DOM.getDocument")),
        ):
            with self.subTest(tool=tool, args=args):
                decision = decide(tool, args, page(""))
                self.assertEqual(decision.verdict, "passed")

    @settings(deadline=None)
    @given(
        x=st.floats(allow_nan=False, allow_infinity=False, width=32),
        y=st.floats(allow_nan=False, allow_infinity=False, width=32),
        kind=st.sampled_from(["mousePressed", "mouseReleased", "mouseMoved"]),
    )
    def test_cdp_clicks_ask_exactly_when_the_element_says_buy(self, x, y, kind):
        lookup = page("Buy now")
        decision = decide(
            "browser_cdp", cdp("Input.dispatchMouseEvent", type=kind, x=x, y=y), lookup
        )
        self.assertEqual(decision.verdict == "asked", kind == "mousePressed")


class PassesTests(unittest.TestCase):
    def test_the_yahoo_chart_range_click_passes(self):
        for label in ("1d", "5d", "1M", "YTD", "Max", "Line", "Indicators"):
            with self.subTest(label=label):
                decision = click(label, YAHOO_CHART)
                self.assertIsNone(decision.ask)
                self.assertEqual(decision.url, "finance.yahoo.com/quote/ANT/chart/")
                self.assertEqual(decision.label, label)

    def test_generic_continue_next_submit_and_confirm_pass_even_on_checkout(self):
        for label in ("Continue", "Next", "Submit", "Confirm", "OK", "Continue to"):
            for url in (
                "https://shop.example/item",
                "https://shop.example/checkout/review",
                "https://pay.example/billing",
            ):
                with self.subTest(label=label, url=url):
                    self.assertIsNone(click(label, url).ask)
                    pressed = decide(
                        "browser_press", {"key": "Enter"}, page(label, url)
                    )
                    self.assertIsNone(pressed.ask)

    def test_ordinary_clicks_and_keys_on_any_site_pass(self):
        for label in (
            "Search",
            "Next page",
            "Add to cart",
            "Payments help center",
            "Sign in",
            "Settings",
            "Show more",
            "Facebook",
            "Books",
            "Sent",
            "",
        ):
            with self.subTest(label=label):
                self.assertIsNone(click(label).ask)
        for key in ("Tab", "ArrowDown", "Escape", "PageDown", "a", "Control+a"):
            with self.subTest(key=key):
                lookup = page("Send", "https://mail.example/compose")
                self.assertIsNone(decide("browser_press", {"key": key}, lookup).ask)
                self.assertEqual(lookup.asked, [None])

    def test_long_text_that_mentions_paying_is_not_a_button(self):
        headline = "Why millions of renters will pay more for electricity this winter"
        self.assertIsNone(click(headline, "https://news.example/").ask)

    def test_terminal_code_delegation_and_other_changes_pass(self):
        for tool, args in (
            ("terminal", {"command": "curl -X POST https://x.y"}),
            ("process_manage", {"action": "kill"}),
            ("execute_code", {"code": "print(1)"}),
            ("delegate_task", {"goal": "book me a flight"}),
            ("write_file", {"path": "a.txt", "content": "x"}),
            ("patch", {}),
            ("mcp__google__create_event", {}),
            ("mcp__google__create_event", {"summary": "Dentist"}),
            ("mcp__gmail__create_draft", {}),
            ("browser_dialog", {"accept": True}),
            ("browser_cdp", {}),
            ("browser_cdp", {"method": "Page.handleJavaScriptDialog", "params": {}}),
            ("browser_vault_list", {}),
            ("browser_vault_list", {"site": "amazon.com"}),
            ("manage_connections", {"action": "execute", "tool": "gmail_list"}),
            ("manage_connections", {"action": "list"}),
        ):
            with self.subTest(tool=tool):
                decision = decide(tool, args, no_browser)
                self.assertIsNone(decision.ask)
                self.assertEqual(decision.verdict, "passed")

    def test_terminal_commands_are_not_logged(self):
        decision = decide("terminal", {"command": "export TOKEN=abc123"}, no_browser)
        self.assertNotIn("abc123", str(decision.record()))

    def test_non_card_typing_passes_and_is_never_logged(self):
        text = "my secret note to Ana"
        decision = decide(
            "browser_type", {"ref": "e4", "text": text}, page("", "https://a.b/c")
        )
        self.assertIsNone(decision.ask)
        self.assertNotIn(text, str(decision.record()))
        self.assertEqual(decision.url, "a.b/c")

    def test_audit_record_names_tool_label_site_and_decision(self):
        decision = click("Buy now", "https://shop.example/item?_token=SECRET123#x")
        self.assertEqual(
            decision.record(),
            {
                "tool": "browser_click",
                "label": "Buy now",
                "url": "shop.example/item",
                "decision": "asked",
                "reason": 'Click "Buy now" on shop.example/item',
            },
        )

    def test_device_tools_pass_without_a_browser(self):
        for tool in (
            "mcp__slate_device__execute_device_code",
            "mcp_slate_device_send_message",
            "kanban_comment",
        ):
            with self.subTest(tool=tool):
                self.assertIsNone(review(tool, {}, no_browser))


class PropertyTests(unittest.TestCase):
    @settings(deadline=None)
    @given(
        tool=st.sampled_from(READS),
        args=st.dictionaries(
            st.sampled_from(["url", "ref", "text", "key", "name", "query"]),
            st.text(max_size=30),
            max_size=4,
        ),
    )
    def test_no_read_tool_ever_asks(self, tool, args):
        self.assertIsNone(review(tool, args, no_browser))

    @settings(deadline=None)
    @given(
        prefix=st.sampled_from(READ_PREFIXES),
        rest=st.from_regex(r"(_[a-z]{1,8}){0,3}", fullmatch=True),
        server=st.from_regex(r"(mcp__[a-z]{1,8}__)?", fullmatch=True),
        wrapped=st.booleans(),
    )
    def test_no_read_named_tool_ever_asks(self, prefix, rest, server, wrapped):
        name = f"{server}{prefix}{rest}"
        if wrapped:
            self.assertIsNone(
                review("tool_call", {"name": name, **INVITING}, no_browser)
            )
            self.assertIsNone(
                review(
                    "manage_connections",
                    {"action": "execute", "tool": name, **INVITING},
                    no_browser,
                )
            )
        else:
            self.assertIsNone(review(name, INVITING, no_browser))

    @settings(deadline=None)
    @given(
        label=st.text(
            alphabet=st.characters(categories=["L", "N", "Zs", "P"]), max_size=60
        ),
        host=st.from_regex(r"[a-z]{1,10}(\.[a-z]{2,6}){1,2}", fullmatch=True),
        path=st.from_regex(r"(/[a-z0-9-]{0,8}){0,3}", fullmatch=True),
    )
    def test_a_click_asks_only_for_a_short_send_or_spend_label(self, label, host, path):
        decision = click(label, f"https://{host}{path}")
        said = " ".join(
            part
            for part in "".join(
                c if c.isascii() and c.isalpha() else " " for c in label
            )
            .lower()
            .split()
        )
        gated = {
            "send",
            "post",
            "reply",
            "email",
            "mail",
            "buy",
            "purchase",
            "order",
            "pay",
            "checkout",
            "check",
            "subscribe",
            "donate",
            "book",
        }
        if not gated & set(said.split()):
            self.assertIsNone(decision.ask)
        self.assertEqual(decision.url, f"{host}{path}")

    @settings(deadline=None)
    @given(
        verb=st.sampled_from(
            ["Send", "Post", "Reply", "Buy", "Purchase", "Pay", "Checkout", "Donate"]
        ),
        before=st.lists(st.sampled_from(["now", "it", "a", "the"]), max_size=2),
        after=st.lists(st.sampled_from(["now", "today", "$5", "message"]), max_size=2),
    )
    def test_a_short_label_with_a_send_or_spend_verb_always_asks(
        self, verb, before, after
    ):
        label = " ".join([*before, verb, *after])
        self.assertIsNotNone(click(label).ask)

    @settings(deadline=None)
    @given(key=st.text(min_size=1, max_size=14))
    def test_keys_that_do_not_activate_never_ask(self, key):
        lookup = page("Buy now", "https://shop.example/x")
        decision = decide("browser_press", {"key": key}, lookup)
        if lookup.asked == [None]:
            self.assertIsNone(decision.ask)


if __name__ == "__main__":
    unittest.main()
