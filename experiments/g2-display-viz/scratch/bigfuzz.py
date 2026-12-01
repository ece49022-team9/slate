import sys, unittest
sys.path.insert(0, "tests")
from hypothesis import given, settings, HealthCheck
import test_display_visuals as t
n = int(sys.argv[1])
big = settings(max_examples=n, deadline=None, suppress_health_check=list(HealthCheck))
plans = {
    "test_device_and_server_agree_on_any_visual_message": t.mutated(),
    "test_device_and_server_agree_on_any_bitmap_chunk": t.chunk_messages(),
    "test_every_visual_card_within_limits_parses_and_draws_like_the_reference": t.visuals(),
}
for name, strategy in plans.items():
    inner = getattr(t.VisualParserTests, name).hypothesis.inner_test
    setattr(t.VisualParserTests, name, big(given(strategy)(inner)))
t.setUpModule()
suite = unittest.TestSuite([t.VisualParserTests(name) for name in plans])
result = unittest.TextTestRunner(verbosity=2).run(suite)
t.tearDownModule()
sys.exit(0 if result.wasSuccessful() else 1)
