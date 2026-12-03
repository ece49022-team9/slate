import asyncio
import threading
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


class ReadClient:
    def __init__(self, api_key="k", base_url="https://api.parallel.ai", timeout=600.0, max_retries=2):
        self.api_key = api_key
        self.base_url = base_url
        self.timeout = timeout
        self.max_retries = max_retries
        self.loop = None

    async def extract(self):
        loop = asyncio.get_running_loop()
        if self.loop is not None and self.loop is not loop:
            raise RuntimeError("Event loop is closed")
        self.loop = loop
        return self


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
        self.assertTrue(bound_reading(web_tools, "k", ReadClient))
        self.assertEqual(getattr(web_tools, SEARCH_SLOT)[1].timeout, SEARCH_SECONDS)
        self.assertEqual(getattr(web_tools, READ_SLOT)[1].timeout, READ_SECONDS)
        self.assertEqual(getattr(web_tools, READ_SLOT)[1].max_retries, 0)
        self.assertFalse(bound_reading(web_tools, "k", ReadClient))

    def test_each_event_loop_reads_pages_with_its_own_client(self):
        web_tools = WebTools()
        self.assertTrue(bound_reading(web_tools, "k", ReadClient))
        reader = getattr(web_tools, READ_SLOT)[1]

        async def twice():
            first = await reader.extract()
            second = await reader.extract()
            return first, second

        used = []
        errors = []

        def run():
            try:
                used.append(asyncio.run(twice()))
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=run) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        used.append(asyncio.run(twice()))
        self.assertEqual(errors, [])
        self.assertTrue(all(first is second for first, second in used))
        self.assertEqual(len({id(first) for first, _ in used}), 5)
        self.assertEqual(
            {(first.api_key, first.timeout, first.max_retries) for first, _ in used},
            {("k", READ_SECONDS, 0)},
        )
        self.assertFalse(bound_reading(web_tools, "k", ReadClient))

    def test_leaves_search_alone_without_a_key(self):
        web_tools = WebTools()
        self.assertFalse(bound_search(web_tools, None, Client))
        self.assertFalse(bound_search(web_tools, "  ", Client))
        self.assertFalse(hasattr(web_tools, SEARCH_SLOT))


if __name__ == "__main__":
    unittest.main()
