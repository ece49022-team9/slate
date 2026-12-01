import unittest

from slate.agent.search_cap import (
    READ_SECONDS,
    READ_SLOT,
    SEARCH_SECONDS,
    SEARCH_SLOT,
    bound_reading,
    bound_search,
)


class Client:
    def __init__(self, timeout=600.0, max_retries=2):
        self.timeout = timeout
        self.max_retries = max_retries

    def with_options(self, *, timeout, max_retries):
        return Client(timeout, max_retries)


class WebTools:
    pass


def hermes_builder(web_tools, builds):
    def build():
        key = "k"
        held = getattr(web_tools, SEARCH_SLOT, None)
        if held is not None and held[0] == key:
            return held[1]
        builds.append(1)
        client = Client()
        setattr(web_tools, SEARCH_SLOT, (key, client))
        return client

    return build


class SearchCapTest(unittest.TestCase):
    def test_caps_hermes_parallel_client_once_per_key(self):
        web_tools = WebTools()
        builds = []
        build = hermes_builder(web_tools, builds)
        self.assertTrue(bound_search(web_tools, "k", build))
        key, client = getattr(web_tools, SEARCH_SLOT)
        self.assertEqual(
            (key, client.timeout, client.max_retries), ("k", SEARCH_SECONDS, 0)
        )
        self.assertFalse(bound_search(web_tools, "k", build))
        self.assertIs(getattr(web_tools, SEARCH_SLOT)[1], client)
        self.assertIs(build(), client)
        self.assertEqual(len(builds), 1)

    def test_a_key_with_surrounding_space_caps_the_client_hermes_uses(self):
        web_tools = WebTools()
        builds = []
        build = hermes_builder(web_tools, builds)
        self.assertTrue(bound_search(web_tools, " k\n", build))
        used = build()
        self.assertEqual((used.timeout, used.max_retries), (SEARCH_SECONDS, 0))
        self.assertFalse(bound_search(web_tools, " k\n", build))
        self.assertEqual(len(builds), 1)

    def test_recaps_after_hermes_rebuilds_for_a_new_key(self):
        web_tools = WebTools()
        setattr(web_tools, SEARCH_SLOT, ("old", Client(SEARCH_SECONDS, 0)))
        fresh = Client()

        def build():
            setattr(web_tools, SEARCH_SLOT, ("new", fresh))
            return fresh

        self.assertTrue(bound_search(web_tools, "new", build))
        key, client = getattr(web_tools, SEARCH_SLOT)
        self.assertEqual((key, client.max_retries), ("new", 0))

    def test_caps_page_reading_separately_from_search(self):
        web_tools = WebTools()
        self.assertTrue(bound_search(web_tools, "k", Client))
        self.assertTrue(bound_reading(web_tools, "k", Client))
        self.assertEqual(getattr(web_tools, SEARCH_SLOT)[1].timeout, SEARCH_SECONDS)
        self.assertEqual(getattr(web_tools, READ_SLOT)[1].timeout, READ_SECONDS)
        self.assertEqual(getattr(web_tools, READ_SLOT)[1].max_retries, 0)
        self.assertFalse(bound_reading(web_tools, "k", Client))

    def test_leaves_search_alone_without_a_key(self):
        web_tools = WebTools()
        self.assertFalse(bound_search(web_tools, None, Client))
        self.assertFalse(bound_search(web_tools, "  ", Client))
        self.assertFalse(hasattr(web_tools, SEARCH_SLOT))


if __name__ == "__main__":
    unittest.main()
