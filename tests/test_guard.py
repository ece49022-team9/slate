import unittest

from hypothesis import given
from hypothesis import strategies as st
from slate.agent.guard import (
    SEARCH_SECONDS,
    bound_search,
    read_only_page,
    review,
)


def no_browser(ref):
    raise AssertionError("browser was not needed")


def page(label, url="https://shop.example/item"):
    def lookup(ref):
        return label, url

    return lookup


class GuardTests(unittest.TestCase):
    def test_message_and_spending_tools_need_approval(self):
        self.assertIn("message", review("send_message", {"target": "Ana"}, no_browser))
        self.assertIn(
            "send", review("mcp__gmail__send_email", {"to": "a@b.c"}, no_browser)
        )
        self.assertIn(
            "money", review("tool_call", {"name": "stripe_create_payment"}, no_browser)
        )

    def test_everyday_tools_and_device_controls_run_without_approval(self):
        for tool in (
            "web_search",
            "read_file",
            "browser_navigate",
            "browser_snapshot",
            "mcp__google__list_events",
            "mcp__github__get_pull_request",
            "search_files",
            "memory",
            "mcp__slate_device__execute_device_code",
            "kanban_comment",
        ):
            with self.subTest(tool=tool):
                self.assertIsNone(review(tool, {}, no_browser))

    def test_browser_clicks_are_judged_by_the_element_they_hit(self):
        self.assertIn(
            "spend", review("browser_click", {"ref": "@e4"}, page("Place your order"))
        )
        self.assertIn("spend", review("browser_click", {"ref": "e9"}, page("Buy now")))
        self.assertIn("send", review("browser_click", {"ref": "e2"}, page("Send")))
        for label in ("Search", "Next page", "Add to cart", "Payments help center"):
            with self.subTest(label=label):
                self.assertIsNotNone(
                    review("browser_click", {"ref": "e1"}, page(label))
                )
                self.assertIsNone(
                    review(
                        "browser_click",
                        {"ref": "e1"},
                        page(label, "https://en.wikipedia.org/wiki/Octopus"),
                    )
                )

    def test_approval_text_names_the_site_without_query_secrets(self):
        lookup = page("Place order", "https://shop.example/cart?_token=SECRET123")
        message = review("browser_click", {"ref": "e2"}, lookup)
        self.assertIn("place order", message)
        self.assertIn("shop.example/cart", message)
        self.assertNotIn("SECRET123", message)

    def test_enter_on_a_checkout_page_and_card_numbers_need_approval(self):
        checkout = page("", "https://shop.example/checkout/review")
        self.assertIsNotNone(review("browser_press", {"key": "Enter"}, checkout))
        self.assertIsNotNone(
            review("browser_press", {"key": "Enter"}, page("", "https://a.b/search"))
        )
        self.assertIsNone(
            review(
                "browser_press",
                {"key": "Enter"},
                page("", "https://www.google.com/search?q=weather"),
            )
        )
        self.assertIsNone(review("browser_press", {"key": "Tab"}, checkout))
        self.assertIsNotNone(
            review("browser_type", {"text": "4242 4242 4242 4242"}, no_browser)
        )
        self.assertIsNone(
            review("browser_type", {"text": "weather in Lafayette"}, no_browser)
        )

    def test_terminal_code_and_connected_apps_need_approval(self):
        self.assertIn(
            "curl -X POST",
            review("terminal", {"command": "curl -X POST https://x.y"}, no_browser),
        )
        self.assertIsNotNone(review("process_manage", {"action": "kill"}, no_browser))
        self.assertIsNotNone(review("execute_code", {"code": "print(1)"}, no_browser))
        self.assertIsNotNone(
            review(
                "manage_connections",
                {"action": "execute", "tool": "gmail_send"},
                no_browser,
            )
        )
        self.assertIsNone(review("manage_connections", {"action": "list"}, no_browser))

    def test_the_donation_link_that_slipped_through_now_needs_approval(self):
        lookup = page(
            "You can support our work with a donation.", "https://www.wikipedia.org/"
        )
        self.assertIsNotNone(review("browser_click", {"ref": "e19"}, lookup))
        donate = page("Donate by credit/debit card", "https://donate.wikimedia.org/w/")
        self.assertIn("money", review("browser_click", {"ref": "e3"}, donate))

    @given(
        host=st.from_regex(r"[a-z]{1,10}(\.[a-z]{2,6}){1,2}", fullmatch=True),
        path=st.from_regex(r"(/[a-z0-9-]{0,8}){0,3}", fullmatch=True),
        label=st.text(max_size=40),
        key=st.sampled_from(["Enter", "Return", "Space", " "]),
    )
    def test_clicks_and_submits_off_the_allowlist_always_need_approval(
        self, host, path, label, key
    ):
        lookup = page(label, f"https://{host}{path}")
        clicked = review("browser_click", {"ref": "e1"}, lookup)
        pressed = review("browser_press", {"key": key}, lookup)
        if not read_only_page(host, path):
            self.assertIsNotNone(clicked)
            self.assertIsNotNone(pressed)
        for tool in ("terminal", "execute_code", "process_manage"):
            self.assertIsNotNone(review(tool, {"command": label}, no_browser))

    def test_tools_that_are_not_known_reads_need_approval(self):
        for tool in (
            "mcp__google__create_event",
            "mcp__github__merge_pull_request",
            "delete_file",
            "mcp__drive__delete_file",
            "delegate_task",
            "write_file",
            "patch",
        ):
            with self.subTest(tool=tool):
                self.assertIsNotNone(review(tool, {}, no_browser))
        self.assertIsNotNone(
            review("tool_call", {"name": "calendar_create_event"}, no_browser)
        )
        self.assertIsNone(
            review("tool_call", {"name": "list_calendar_events"}, no_browser)
        )

    @given(
        name=st.from_regex(
            r"(mcp__[a-z]{1,6}__)?[a-z]{1,8}(_[a-z]{1,8}){0,2}", fullmatch=True
        )
    )
    def test_only_known_reads_run_without_approval(self, name):
        decided = review(name, {}, no_browser)
        short = name.rsplit("__", 1)[-1]
        known = (
            name.startswith(("mcp__slate_device__", "kanban_"))
            or short.startswith(
                ("get", "list", "search", "read", "fetch", "query", "describe")
            )
            or name
            in (
                "web_search",
                "web_extract",
                "browser_navigate",
                "browser_snapshot",
                "browser_vision",
                "browser_get_images",
                "browser_console",
                "browser_scroll",
                "browser_back",
                "browser_wait",
                "read_file",
                "search_files",
                "session_search",
                "vision_analyze",
                "skill_view",
                "skills_list",
                "todo_list",
                "memory",
                "clarify",
                "browser_type",
            )
        )
        if not known:
            self.assertIsNotNone(decided)

    @given(
        key=st.text(min_size=1, max_size=14),
        host=st.from_regex(r"[a-z]{1,10}\.(com|net|org)", fullmatch=True),
    )
    def test_only_navigation_keys_press_freely_off_the_allowlist(self, key, host):
        decided = review("browser_press", {"key": key}, page("", f"https://{host}/x"))
        navigation = "".join(key.lower().split()) in (
            "tab",
            "shift+tab",
            "arrowup",
            "arrowdown",
            "arrowleft",
            "arrowright",
            "up",
            "down",
            "left",
            "right",
            "escape",
            "esc",
            "pageup",
            "pagedown",
            "home",
            "end",
        )
        if not navigation and not read_only_page(host, "/x"):
            self.assertIsNotNone(decided)

    def test_modified_enter_keys_need_approval(self):
        lookup = page("", "https://mail.example/compose")
        for key in ("Control+Enter", "Meta+Enter", "NumpadEnter", "Shift+Enter"):
            with self.subTest(key=key):
                self.assertIsNotNone(review("browser_press", {"key": key}, lookup))
        for key in ("Tab", "ArrowDown", "Escape", "PageDown"):
            with self.subTest(key=key):
                self.assertIsNone(review("browser_press", {"key": key}, lookup))


class Client:
    def __init__(self, timeout=600.0, max_retries=2, built=None):
        self.timeout = timeout
        self.max_retries = max_retries
        self.built = built

    def with_options(self, *, timeout, max_retries):
        return Client(timeout, max_retries, self.built)


class WebTools:
    pass


class SearchCapTest(unittest.TestCase):
    def test_caps_hermes_parallel_client_once_per_key(self):
        web_tools = WebTools()
        builds = []

        def build():
            held = getattr(web_tools, "_parallel_client", None)
            if held is not None:
                return held[1]
            builds.append(1)
            return Client()

        self.assertTrue(bound_search(web_tools, "k", build))
        key, client = web_tools._parallel_client
        self.assertEqual(
            (key, client.timeout, client.max_retries), ("k", SEARCH_SECONDS, 0)
        )
        self.assertFalse(bound_search(web_tools, "k", build))
        self.assertIs(web_tools._parallel_client[1], client)
        self.assertEqual(len(builds), 1)

    def test_recaps_after_hermes_rebuilds_for_a_new_key(self):
        web_tools = WebTools()
        bound_search(web_tools, "old", Client)
        self.assertTrue(bound_search(web_tools, "new", Client))
        self.assertEqual(web_tools._parallel_client[0], "new")
        self.assertEqual(web_tools._parallel_client[1].max_retries, 0)

    def test_leaves_search_alone_without_a_key(self):
        web_tools = WebTools()
        self.assertFalse(bound_search(web_tools, None, Client))
        self.assertFalse(bound_search(web_tools, "", Client))
        self.assertFalse(hasattr(web_tools, "_parallel_client"))


if __name__ == "__main__":
    unittest.main()
