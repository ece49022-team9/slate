import asyncio
import unittest
from contextlib import aclosing, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from slate.voice import client
from slate.voice.client import Pause, moshi_stream, pause_item
from slate.voice.queues import QueueSender, coalesce


class Recorder:
    def __init__(self) -> None:
        self.sent: list[list] = []

    def put(self, value) -> None:
        self.sent.append([value])

    def put_many(self, values) -> None:
        self.sent.append(list(values))


class QueueSenderTests(unittest.TestCase):
    def test_coalesce_joins_runs_of_text_and_keeps_tagged_items_in_order(self):
        pause = {"step": 3, "pause": [0.1, 0.2, 0.3, 0.4]}
        self.assertEqual(
            coalesce([" Set", " a", pause, " timer", b"\x01", b"\x02", pause, pause]),
            [" Set a", pause, " timer", b"\x01\x02", pause, pause],
        )

    def test_text_only_batches_still_arrive_as_one_put(self):
        outgoing = Recorder()
        sender = QueueSender(outgoing)
        for piece in (" What", " is", " seven"):
            sender.put(piece)
        sender.close()
        self.assertEqual(
            "".join(v for batch in outgoing.sent for v in batch), " What is seven"
        )
        self.assertTrue(all(len(batch) == 1 for batch in outgoing.sent))

    def test_mixed_batches_keep_every_item_in_order(self):
        outgoing = Recorder()
        sender = QueueSender(outgoing)
        items = []
        for step in range(40):
            items.append(f" w{step}")
            items.append({"step": step, "pause": [0.0, 0.1, 0.2, 0.3]})
        for item in items:
            sender.put(item)
        sender.close()
        flat = [value for batch in outgoing.sent for value in batch]
        self.assertEqual([v for v in flat if isinstance(v, dict)], items[1::2])
        self.assertEqual(
            "".join(v for v in flat if isinstance(v, str)), "".join(items[::2])
        )


class PauseItemTests(unittest.TestCase):
    def test_reads_a_valid_item(self):
        pause = pause_item({"step": 25, "pause": [0.01, 0.2, 0.7, 0.9]})
        self.assertEqual(pause, Pause(25, (0.01, 0.2, 0.7, 0.9)))
        self.assertAlmostEqual(pause.seconds, 2.08)

    def test_rejects_malformed_items(self):
        for value in (
            {"step": -1, "pause": [0.1]},
            {"step": "1", "pause": [0.1]},
            {"step": 1, "pause": []},
            {"step": 1, "pause": [1.5]},
            {"step": 1, "pause": ["0.1"]},
            {"step": 1},
            [1, [0.1]],
            b"\x00",
        ):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                pause_item(value)


class MoshiStreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.incoming: list = []
        self.outgoing: asyncio.Queue = asyncio.Queue()
        self.done = asyncio.Event()

        async def result():
            await self.done.wait()
            return {}

        self.call = SimpleNamespace(
            get=SimpleNamespace(aio=AsyncMock(side_effect=result)),
            cancel=SimpleNamespace(aio=AsyncMock()),
        )
        self.spawn = AsyncMock(return_value=self.call)
        model = SimpleNamespace(
            transcribe=SimpleNamespace(spawn=SimpleNamespace(aio=self.spawn))
        )

        async def put_incoming(value):
            self.incoming.append(value)

        async def get_many(count):
            values = [await self.outgoing.get()]
            while len(values) < count and not self.outgoing.empty():
                values.append(self.outgoing.get_nowait())
            return values

        queues = iter(
            [
                SimpleNamespace(put=SimpleNamespace(aio=put_incoming)),
                SimpleNamespace(
                    put=SimpleNamespace(aio=self.outgoing.put),
                    get_many=SimpleNamespace(aio=get_many),
                ),
            ]
        )

        @asynccontextmanager
        async def ephemeral():
            yield next(queues)

        for target in (
            patch("slate.voice.client.modal.Queue.ephemeral", ephemeral),
            patch(
                "slate.voice.client.modal.Cls.from_name",
                return_value=Mock(return_value=model),
            ),
        ):
            target.start()
            self.addCleanup(target.stop)

    async def audio(self):
        yield b"\x00\x00" * 480

    async def test_old_callers_send_the_old_arguments_and_get_only_text(self):
        for piece in (" Set a", " timer."):
            await self.outgoing.put(piece)
        self.done.set()
        pieces = [piece async for piece in moshi_stream(self.audio())]
        self.assertEqual(pieces, [" Set a", " timer."])
        args, kwargs = self.spawn.await_args
        self.assertEqual(len(args), 3)
        self.assertEqual(kwargs, {})

    async def test_pause_items_arrive_between_text_when_requested(self):
        for item in (
            {"step": 12, "pause": [0.0, 0.1, 0.2, 0.3]},
            " Set",
            {"step": 13, "pause": [0.5, 0.6, 0.7, 0.8]},
        ):
            await self.outgoing.put(item)
        self.done.set()
        pieces = [
            piece
            async for piece in moshi_stream(
                self.audio(), pauses=True, flush_seconds=0.25
            )
        ]
        self.assertEqual(
            pieces,
            [Pause(12, (0.0, 0.1, 0.2, 0.3)), " Set", Pause(13, (0.5, 0.6, 0.7, 0.8))],
        )
        self.assertEqual(
            self.spawn.await_args.kwargs, {"pauses": True, "flush_seconds": 0.25}
        )

    async def test_unrequested_pause_items_fail_the_stream_and_cancel_the_call(self):
        await self.outgoing.put({"step": 1, "pause": [0.1]})
        with self.assertRaisesRegex(RuntimeError, "not requested"):
            async with aclosing(moshi_stream(self.audio())) as stream:
                async for _ in stream:
                    pass
        self.call.cancel.aio.assert_awaited()


if __name__ == "__main__":
    unittest.main()


class FeatureCheckTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        client._features.clear()

    async def test_an_old_speech_app_without_features_means_no_hints(self):
        with patch.object(
            client.modal.Cls, "from_name", side_effect=RuntimeError("gone")
        ):
            self.assertFalse(await client.stt_pauses())

    async def test_a_new_speech_app_is_asked_once_per_five_minutes(self):
        model = Mock()
        model.features.remote.aio = AsyncMock(return_value=["pauses", "flush_seconds"])
        with patch.object(
            client.modal.Cls, "from_name", return_value=Mock(return_value=model)
        ):
            self.assertTrue(await client.stt_pauses())
            self.assertTrue(await client.stt_pauses())
        self.assertEqual(model.features.remote.aio.await_count, 1)
