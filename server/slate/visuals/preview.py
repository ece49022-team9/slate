import io
import logging
from collections import OrderedDict
from dataclasses import replace

from PIL import Image

from slate.screen.cards import VISUAL_KINDS
from slate.screen.draw import rgb888
from slate.screen.screens import RESPOND, Scene, render

logger = logging.getLogger("slate.visuals.preview")
KEPT = 16
SCREEN_KINDS = (*VISUAL_KINDS, "weather", "list", "answer")


class Pictures:
    def __init__(self) -> None:
        self.blobs: OrderedDict[str, bytes] = OrderedDict()

    def keep(self, turn_id: str, blob: bytes) -> None:
        self.blobs[turn_id] = blob
        self.blobs.move_to_end(turn_id)
        while len(self.blobs) > KEPT:
            self.blobs.popitem(last=False)

    def blob(self, turn_id: str) -> bytes | None:
        return self.blobs.get(turn_id)


PICTURES = Pictures()


def screen_png(card: dict, blob: bytes | None) -> bytes | None:
    kind = card.get("kind")
    if kind not in SCREEN_KINDS:
        return None
    data = card.get("data", {})
    if not isinstance(data, dict):
        return None
    shown = {"kind": kind, **data}
    if kind == "image":
        if blob is None:
            return None
        shown["blob"] = blob
    try:
        canvas = render(replace(Scene(), state=RESPOND, content="card", card=shown))
    except (KeyError, ValueError, IndexError, TypeError) as error:
        logger.error("slate.visuals.preview: could not draw a %s card: %r", kind, error)
        return None
    buffer = io.BytesIO()
    Image.fromarray(rgb888(canvas.pixels())).save(buffer, "PNG")
    return buffer.getvalue()
