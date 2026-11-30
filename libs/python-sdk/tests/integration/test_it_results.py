"""A queued result is stored before the ack; a redelivery never runs twice."""
from __future__ import annotations

import asyncio
import json

import nats
from nats.js.api import ConsumerConfig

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

    async def test_command_redelivered_after_a_crash_is_not_run_again(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        nc, sub = await self._results_reader()
        try:
            await self.wire.queue("hold", run, 1, params={"seconds": 60})
            await self.wait_for_log("EXEC hold")
            self.edge.kill()
            self.edge.start()
            await self.wire.wait_online()
            # JetStream redelivers after ack_wait (30 s).
            results = await self._read(sub, timeout=45)
        finally:
            await nc.close()
        self.assertEqual(len(results), 1, results)
        response = results[0]["response"]
        self.assertEqual(response["code"], "EXECUTION_ERROR")
        self.assertIn("Outcome unknown", response["message"])
        self.assertEqual(self.edge_log().count("EXEC hold"), 1)

    async def _read_n(self, sub, n: int, timeout: float) -> list[dict]:
        out: list[dict] = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while len(out) < n and loop.time() < deadline:
            out += await self._read(sub, timeout=max(1, deadline - loop.time()))
        return out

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
        by_step = {r["command"]["step_number"]: r["response"] for r in results}
        self.assertEqual(by_step[1]["code"], "EXECUTION_ERROR", results)
        self.assertIn("Outcome unknown", by_step[1]["message"])
        self.assertEqual(by_step[2]["code"], "COMMAND_CANCELLED", results)
        self.assertIn("Skipped", by_step[2]["message"])
        self.assertEqual(self.edge_log().count("EXEC hold"), 1)
        self.assertNotIn("EXEC echo", self.edge_log())
