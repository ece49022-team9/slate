import logging
import queue
import threading

logger = logging.getLogger("slate.voice.queues")
JOINED = (bytes, str)


def coalesce(values: list) -> list:
    runs: list[list] = []
    for value in values:
        if runs and type(value) in JOINED and type(value) is type(runs[-1][0]):
            runs[-1].append(value)
        else:
            runs.append([value])
    return [
        type(run[0])().join(run) if type(run[0]) in JOINED else run[0] for run in runs
    ]


class QueueSender:
    def __init__(self, outgoing) -> None:
        self.outgoing = outgoing
        self.pending = queue.SimpleQueue()
        self.error = None
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def put(self, value: object) -> None:
        self.pending.put(value)

    def run(self) -> None:
        finished = False
        while not finished:
            values = [self.pending.get()]
            while not self.pending.empty():
                values.append(self.pending.get())
            finished = values[-1] is None
            batch = coalesce([value for value in values if value is not None])
            if not batch or self.error is not None:
                continue
            try:
                if len(batch) == 1:
                    self.outgoing.put(batch[0])
                else:
                    self.outgoing.put_many(batch)
            except Exception as error:
                logger.exception("slate.voice: sending to the caller's queue failed")
                self.error = error

    def close(self) -> None:
        self.pending.put(None)
        self.thread.join()
        if self.error is not None:
            raise RuntimeError("slate.voice: streamed output was lost") from self.error
