import asyncio
import inspect
import logging

import aiohttp
import modal
from modal._runtime import asgi

logger = logging.getLogger("slate.relay")
DROPPED_HEADERS = frozenset({"sec-websocket-extensions"})
UNSENDABLE_CODES = frozenset({1005, 1006, 1015})
LOST_CODE = 1011
LOST_REASON = "Service connection lost"
CLOSE_GRACE_S = 5
RELAY_PARAMETERS = ["session", "scope", "receive", "send"]


def sendable(code: int | None) -> int | None:
    if code is None or code in UNSENDABLE_CODES:
        return None
    if 1000 <= code <= 1014 or 3000 <= code <= 4999:
        return code
    return None


def forwarded_headers(scope: dict) -> list[tuple[str, str]]:
    return [
        (name.decode(), value.decode())
        for name, value in scope["headers"]
        if name.decode().lower() not in DROPPED_HEADERS
    ]


async def relay_websocket(
    session: aiohttp.ClientSession, scope: dict, receive, send
) -> None:
    first = await receive()
    if first["type"] == "websocket.disconnect":
        return
    if first["type"] != "websocket.connect":
        raise RuntimeError(f"slate.relay: unexpected first message {first['type']}")
    path = scope["path"]
    if scope.get("query_string"):
        path += "?" + scope["query_string"].decode()
    try:
        upstream = await session.ws_connect(
            url=path,
            headers=forwarded_headers(scope),
            protocols=scope.get("subprotocols", []),
        )
    except aiohttp.WSServerHandshakeError as error:
        logger.warning(
            "slate.relay: the service refused the upgrade for %s with HTTP %s",
            scope["path"],
            error.status,
        )
        await send({"type": "websocket.close", "code": 1008, "reason": ""})
        return
    async with upstream:
        await send({"type": "websocket.accept", "subprotocol": upstream.protocol})
        client_gone = asyncio.Event()
        to_upstream = asyncio.create_task(
            client_to_upstream(upstream, receive, client_gone)
        )
        to_client = asyncio.create_task(upstream_to_client(upstream, send, client_gone))
        try:
            await asyncio.wait(
                [to_upstream, to_client], return_when=asyncio.FIRST_COMPLETED
            )
            if client_gone.is_set() and not to_upstream.done():
                await asyncio.wait([to_upstream], timeout=CLOSE_GRACE_S)
        finally:
            for task in (to_upstream, to_client):
                task.cancel()
            await asyncio.gather(to_upstream, to_client, return_exceptions=True)
        for task in (to_upstream, to_client):
            if not task.cancelled() and task.exception() is not None:
                logger.warning(
                    "slate.relay: websocket relay for %s ended on %r",
                    scope["path"],
                    task.exception(),
                )


async def client_to_upstream(
    upstream: aiohttp.ClientWebSocketResponse, receive, client_gone: asyncio.Event
) -> None:
    while True:
        message = await receive()
        if message["type"] == "websocket.disconnect":
            client_gone.set()
            await upstream.close(code=sendable(message.get("code")) or 1000)
            return
        if message["type"] != "websocket.receive":
            raise RuntimeError(f"slate.relay: unexpected message {message['type']}")
        if upstream.closed:
            continue
        try:
            if message.get("text") is not None:
                await upstream.send_str(message["text"])
            elif message.get("bytes") is not None:
                await upstream.send_bytes(message["bytes"])
        except (aiohttp.ClientError, OSError):
            continue


async def upstream_to_client(
    upstream: aiohttp.ClientWebSocketResponse, send, client_gone: asyncio.Event
) -> None:
    while True:
        message = await upstream.receive()
        if client_gone.is_set() and message.type not in (
            aiohttp.WSMsgType.TEXT,
            aiohttp.WSMsgType.BINARY,
        ):
            return
        if message.type is aiohttp.WSMsgType.TEXT:
            await send({"type": "websocket.send", "text": message.data})
        elif message.type is aiohttp.WSMsgType.BINARY:
            await send({"type": "websocket.send", "bytes": message.data})
        elif message.type is aiohttp.WSMsgType.CLOSE:
            code = sendable(int(message.data or 1000))
            await send(
                {
                    "type": "websocket.close",
                    "code": code or LOST_CODE,
                    "reason": (message.extra or "") if code else LOST_REASON,
                }
            )
            return
        elif message.type in (aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
            code = sendable(upstream.close_code)
            await send(
                {
                    "type": "websocket.close",
                    "code": code or LOST_CODE,
                    "reason": "" if code else LOST_REASON,
                }
            )
            return
        elif message.type is aiohttp.WSMsgType.ERROR:
            logger.warning(
                "slate.relay: websocket error from the service: %r", message.data
            )
            await send(
                {"type": "websocket.close", "code": LOST_CODE, "reason": LOST_REASON}
            )
            return


def calls_relay(web_server_proxy) -> bool:
    proxy = web_server_proxy("127.0.0.1", 8000)
    return "_proxy_websocket_request" in proxy.__code__.co_names


def install() -> bool:
    original = getattr(asgi, "_proxy_websocket_request", None)
    if original is relay_websocket:
        return True
    if (
        original is None
        or list(inspect.signature(original).parameters) != RELAY_PARAMETERS
        or not calls_relay(asgi.web_server_proxy)
    ):
        logger.error(
            "slate.relay: Modal %s has no websocket relay of the expected shape; "
            "close codes will not reach device sockets",
            modal.__version__,
        )
        return False
    asgi._proxy_websocket_request = relay_websocket
    logger.info(
        "slate.relay: replaced Modal %s websocket relay so close codes, reasons "
        "and every frame reach the client",
        modal.__version__,
    )
    return True
