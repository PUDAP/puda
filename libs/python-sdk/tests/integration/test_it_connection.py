"""Broker restarts: one connection, one pull loop, the pause latch and the run survive (D-4)."""
from __future__ import annotations

import asyncio
import time

from nats_harness import EdgeTestCase, new_run


class ConnectionTests(EdgeTestCase):
    async def test_broker_restart_keeps_one_connection_and_republishes(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        self.assertEqual(self.broker.connection_count(), 2)

        self.broker.restart()
        await self.wire.wait_online(timeout=20)
        deadline = time.monotonic() + 10
        while self.broker.connection_count() != 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        await asyncio.sleep(1)  # a duplicate connect() would show up in this window

        self.assertEqual(self.broker.connection_count(), 2)  # wire + edge
        self.assertEqual(await self.wire.pong_count(), 1)
        state = await self.wire.state()
        self.assertEqual((state["state"], state["run_id"]), ("idle", run))
        self.assertEqual((await self.wire.run("echo", run, 1, params={"message": "after"}))["status"], "success")

    async def test_queue_stays_serial_after_reconnect(self) -> None:
        """One pull loop after reconnects: the second command starts after the first finishes."""
        run = new_run()
        await self.wire.call("start", run)
        for _ in range(2):
            self.broker.restart()
            await self.wire.wait_online(timeout=20)
        await self.wire.queue("hold", run, 1, params={"seconds": 2})
        await self.wire.queue("echo", run, 2, params={"message": "second"})
        first = await self.wire.response("queue", "hold", run, 1, timeout=15)
        second = await self.wire.response("queue", "echo", run, 2, timeout=15)
        self.assertEqual((first["status"], second["status"]), ("success", "success"), (first, second))
        log = self.edge_log()
        self.assertLess(log.index("DONE hold"), log.index("EXEC echo second"), "commands overlapped")

    async def test_pause_holds_after_reconnect(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        self.broker.restart()
        await self.wire.wait_online(timeout=20)
        await self.wire.call("pause")
        await self.wire.queue("echo", run, 1, params={"message": "while-paused"})
        await asyncio.sleep(3)
        self.assertNotIn("EXEC echo while-paused", self.edge_log())
        await self.wire.call("resume")
        self.assertEqual((await self.wire.response("queue", "echo", run, 1))["status"], "success")
