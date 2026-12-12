"""A Terminal's keep-alive ping ends quietly when the browser has gone."""

import asyncio
import unittest
from unittest.mock import patch

from starlette.websockets import WebSocketDisconnect

from mniplab.webserver import websocket as ws_module


class GoneSocket:
    """A WebSocket stand-in whose browser disconnected before the ping."""

    async def send_json(self, _: object) -> None:
        raise WebSocketDisconnect(code=1006)


class PingLoopTests(unittest.IsolatedAsyncioTestCase):
    """`ping_loop` runs as a task nobody awaits, so it must not raise."""

    async def test_a_ping_to_a_disconnected_browser_ends_the_loop(self) -> None:
        real_sleep = asyncio.sleep

        async def no_wait(_: float) -> None:
            await real_sleep(0)

        with patch.object(ws_module.asyncio, "sleep", no_wait):
            await asyncio.wait_for(
                ws_module.ping_loop(GoneSocket()),  # type: ignore[arg-type]
                timeout=1,
            )
