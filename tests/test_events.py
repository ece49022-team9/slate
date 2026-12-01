import asyncio
import unittest

from slate.access.events import EventBus, ObservableLatest


class EventBusTests(unittest.IsolatedAsyncioTestCase):
    async def test_publish_delivers_to_all_subscribers(self) -> None:
        bus = EventBus()
        async with bus.subscribe() as q1, bus.subscribe() as q2:
            bus.publish({"type": "device", "device_id": "abc", "online": True})
            self.assertEqual(
                await asyncio.wait_for(q1.get(), 1),
                {"type": "device", "device_id": "abc", "online": True},
            )
            self.assertEqual(
                await asyncio.wait_for(q2.get(), 1),
                {"type": "device", "device_id": "abc", "online": True},
            )
        self.assertEqual(len(bus.subscribers), 0)

    async def test_slow_subscriber_drops_oldest_without_blocking(self) -> None:
        bus = EventBus(maxsize=2)
        async with bus.subscribe() as q:
            bus.publish({"seq": 1})
            bus.publish({"seq": 2})
            bus.publish({"seq": 3})
            self.assertEqual(q.get_nowait(), {"seq": 2})
            self.assertEqual(q.get_nowait(), {"seq": 3})

    async def test_observable_latest_emits_turn_event(self) -> None:
        bus = EventBus()
        latest = ObservableLatest(bus)
        async with bus.subscribe() as q:
            latest["dev123"] = (
                "turn-9",
                {"transcript": "Hello", "reply": "Hi there."},
            )
            event = await asyncio.wait_for(q.get(), 1)
            self.assertEqual(
                event,
                {
                    "type": "turn",
                    "device_id": "dev123",
                    "turn_id": "turn-9",
                    "transcript": "Hello",
                    "reply": "Hi there.",
                    "online": True,
                },
            )


if __name__ == "__main__":
    unittest.main()
