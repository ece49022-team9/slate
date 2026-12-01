import os, sys, time
os.chdir("/opt/hermes"); sys.path.insert(0, "/opt/hermes")
import plugins.web.parallel.provider as p
import tools.web_tools as w
c = p._get_sync_client()
d = c.with_options(timeout=6.0, max_retries=0)
print(type(c).__name__, c.timeout, c.max_retries, "->", d.timeout, d.max_retries)
w._parallel_client = (os.environ["PARALLEL_API_KEY"], d)
print(p._get_sync_client() is d)
t = time.monotonic()
r = p._get_sync_client().with_options(timeout=0.01).beta.search(search_queries=["x"], objective="x", mode="one-shot", max_results=1) if False else None
try:
    d.with_options(timeout=0.05).beta.search(search_queries=["weather"], objective="weather", mode="one-shot", max_results=1)
except Exception as error:
    print("timed out as expected:", type(error).__name__, round(time.monotonic() - t, 2))
