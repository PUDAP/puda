"""Queued delivery on a real broker: results survive outages and crashes, the
queue cap refuses new commands, and a NAK keeps its place in line."""
from __future__ import annotations

import asyncio
import json

import nats
from nats.js.api import ConsumerConfig
from nats.js.errors import APIError

from puda.command_processor import CommandProcessor
from puda.edge_nats_client import COMMAND_QUEUE_PER_MACHINE

from nats_harness import EdgeTestCase, new_run


class ResultDurabilityTests(EdgeTestCase):
    async def _results_reader(self):
        """A durable consumer on RESPONSE_QUEUE: survives broker restarts, unlike core taps."""
        nc = await nats.connect(self.broker.url, max_reconnect_attempts=-1, reconnect_time_wait=0.2)
        js = nc.jetstream()
        subject = f"puda.{self.machine_id}.cmd.response.queue"
        durable = f"it_results_{self.machine_id}"
        sub = await js.pull_subscribe(subject, durable=durable, stream="RESPONSE_QUEUE",
                                      config=ConsumerConfig(durable_name=durable, filter_subject=subject,
                                                            ack_policy="explicit"))
        return nc, sub

    async def _read(self, sub, timeout: float = 30) -> list[dict]:
        out = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            try:
                for msg in await sub.fetch(10, timeout=1):
                    out.append(json.loads(msg.data))
                    await msg.ack()
            except Exception:
                pass
            if out:
                return out
        return out

    async def _read_n(self, sub, n: int, timeout: float) -> list[dict]:
        out: list[dict] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while len(out) < n and loop.time() < deadline:
            out += await self._read(sub, timeout=max(1, deadline - loop.time()))
        return out

    async def test_result_survives_a_broker_outage_at_completion(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        nc, sub = await self._results_reader()
        try:
            await self.wire.queue("hold", run, 1, params={"seconds": 2})
            await self.wait_for_log("EXEC hold")
            self.broker.stop()  # the command finishes while the broker is down
            await asyncio.sleep(4)
            self.broker.start()
            results = await self._read(sub)
        finally:
            await nc.close()
        self.assertEqual([(r["command"]["name"], r["response"]["status"]) for r in results], [("hold", "success")])
        self.assertEqual(self.edge_log().count("EXEC hold"), 1)

    async def test_commands_queued_before_a_graceful_restart_are_skipped(self) -> None:
        # The field repro: paused run, two commands waiting, edge restarted.
        run = new_run()
        await self.wire.call("start", run)
        await self.wire.call("pause", "")
        nc, sub = await self._results_reader()
        try:
            await self.wire.queue("echo", run, 1, params={"message": "a"})
            await self.wire.queue("echo", run, 2, params={"message": "b"})
            await asyncio.sleep(1)
            self.edge.stop()
            self.edge.start()
            await self.wire.wait_online()
            results = await self._read_n(sub, 2, timeout=45)
        finally:
            await nc.close()
        self.assertEqual(sorted(r["command"]["step_number"] for r in results), [1, 2], results)
        for r in results:
            self.assertEqual(r["response"]["code"], "COMMAND_CANCELLED", r)
            self.assertIn("Skipped", r["response"]["message"])
        self.assertNotIn("EXEC echo", self.edge_log())

    async def test_crash_reports_only_the_running_command_as_unknown(self) -> None:
        # JetStream redelivers the running command after ack_wait (30 s); it is
        # answered outcome-unknown and never run again.
        run = new_run()
        await self.wire.call("start", run)
        nc, sub = await self._results_reader()
        try:
            await self.wire.queue("hold", run, 1, params={"seconds": 60})
            await self.wait_for_log("EXEC hold")
            await self.wire.queue("echo", run, 2, params={"message": "behind"})
            await asyncio.sleep(0.5)
            self.edge.kill()
            self.edge.start()
            await self.wire.wait_online()
            results = await self._read_n(sub, 2, timeout=45)
        finally:
            await nc.close()
        self.assertEqual(len(results), 2, results)
        by_step = {r["command"]["step_number"]: r["response"] for r in results}
        self.assertEqual(by_step[1]["code"], "EXECUTION_ERROR", results)
        self.assertIn("Outcome unknown", by_step[1]["message"])
        self.assertEqual(by_step[2]["code"], "COMMAND_CANCELLED", results)
        self.assertIn("Skipped", by_step[2]["message"])
        self.assertEqual(self.edge_log().count("EXEC hold"), 1)
        self.assertNotIn("EXEC echo", self.edge_log())


class QueueCapTests(EdgeTestCase):
    async def test_eleventh_command_is_refused_and_none_is_deleted(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.wire.call("pause")  # the edge stops pulling; commands wait in the stream
        for step in range(1, COMMAND_QUEUE_PER_MACHINE + 1):
            await self.wire.queue("echo", run, step, params={"message": f"m{step}"})
        with self.assertRaises(APIError) as refused:
            await self.wire.queue("echo", run, COMMAND_QUEUE_PER_MACHINE + 1, params={"message": "extra"})
        self.assertEqual(refused.exception.err_code, 10077)
        await self.wire.call("resume")
        for step in range(1, COMMAND_QUEUE_PER_MACHINE + 1):
            response = await self.wire.response("queue", "echo", run, step, timeout=20)
            self.assertEqual(response["status"], "success", response)
        await asyncio.sleep(0.5)
        log = self.edge_log()
        self.assertEqual([f"EXEC echo m{s}" in log for s in range(1, COMMAND_QUEUE_PER_MACHINE + 1)],
                         [True] * COMMAND_QUEUE_PER_MACHINE)
        self.assertNotIn("EXEC echo extra", log)


class NakOrderTests(EdgeTestCase):
    async def test_confirmed_nak_is_redelivered_before_newer_commands(self) -> None:
        """A command NAKed at the instant of pausing runs first on resume."""
        self.edge.stop()
        nc = await nats.connect(self.broker.url)
        try:
            js = nc.jetstream()
            subject = "puda.nak-order.cmd.queue"
            for body in (b"first", b"second", b"third"):
                await js.publish(subject, body)
            sub = await js.pull_subscribe(subject, durable="cmd_queue_nak-order", stream="COMMAND_QUEUE",
                                          config=ConsumerConfig(durable_name="cmd_queue_nak-order",
                                                                filter_subject=subject, ack_policy="explicit",
                                                                deliver_policy="all"))
            first = (await sub.fetch(1, timeout=2))[0]
            await CommandProcessor._nak_confirmed(first)
            order = []
            for _ in range(3):
                msg = (await sub.fetch(1, timeout=2))[0]
                order.append(msg.data)
                await msg.ack()
            self.assertEqual(order, [b"first", b"second", b"third"])
        finally:
            await nc.close()
            self.edge.start()
            await self.wire.wait_online()
