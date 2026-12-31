"""Concurrent commands on a real broker (§8.7): ``record`` is concurrent, everything else is not."""
from __future__ import annotations

import asyncio
import json

import nats
from nats.js.api import ConsumerConfig

from nats_harness import EdgeTestCase, new_run


class ConcurrentTests(EdgeTestCase):
    async def record(self, run: str, step: int, channel: int, points: int = 20) -> None:
        await self.wire.queue("record", run, step, params={"channel": channel, "points": points, "interval": 0.1})

    async def channels(self) -> list[int]:
        return [entry["params"]["channel"] for entry in (await self.wire.state()).get("running", [])]

    async def wait_state(self, state: str, run: str | None) -> dict:
        for _ in range(100):
            value = await self.wire.state()
            if (value["state"], value["run_id"]) == (state, run):
                return value
            await asyncio.sleep(0.05)
        raise AssertionError(value)

    async def test_two_run_together_and_the_others_wait_in_order(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.record(run, 1, 1)
        await self.record(run, 1, 2, points=30)
        await self.wire.queue("echo", run, 2, params={"message": "alone"})
        await self.record(run, 3, 3, points=2)  # must not overtake echo
        await self.wait_for_log("EXEC record ch1")
        await self.wait_for_log("EXEC record ch2")
        self.assertEqual(await self.channels(), [1, 2])
        refused = await self.wire.call("end", run)
        self.assertEqual([e["params"]["channel"] for e in refused["data"]["running"]], [1, 2])
        self.assertEqual(refused["data"]["queued"], 2)
        started = {e["command_id"]: e["started_at"] for e in (await self.wire.state())["running"]}

        self.assertEqual((await self.wire.response("queue", "echo", run, 2))["status"], "success")
        self.assertEqual((await self.wire.response("queue", "record", run, 3))["status"], "success")
        together = self.wire.matching("queue", "record", run, 1)
        self.assertEqual([len(r["response"]["data"]["rows"]) for r in together], [20, 30])
        self.assertEqual(started, {r["header"]["command_id"]: r["response"]["started_at"] for r in together})
        # The times show the overlap, and that echo waited although it was sent at once.
        times = [(r["response"]["started_at"], r["response"]["completed_at"]) for r in together]
        self.assertLess(max(start for start, _ in times), min(end for _, end in times))
        echo = self.wire.matching("queue", "echo", run, 2)[0]["response"]
        self.assertGreater(echo["started_at"], max(end for _, end in times))
        calls = [line.split(" INFO ")[1] for line in self.edge_log().splitlines() if "driver INFO E" in line or "driver INFO D" in line]
        self.assertEqual(sorted(calls[:2]), ["EXEC record ch1", "EXEC record ch2"])
        self.assertEqual(calls[2:], ["DONE record ch1", "DONE record ch2", "EXEC echo alone",
                                     "EXEC record ch3", "DONE record ch3"])
        self.assertNotIn("running", await self.wait_state("idle", run))

    async def test_one_failure_ends_the_run_and_the_other_finishes(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.record(run, 1, 1)
        await self.wait_for_log("EXEC record ch1")  # each runs in its own thread: the first to arrive gets the channel
        await self.record(run, 2, 1)
        self.assertEqual((await self.wire.response("queue", "record", run, 2))["code"], "EXECUTION_ERROR")
        await self.record(run, 3, 2)
        refused = await self.wire.response("queue", "record", run, 3)
        self.assertEqual((refused["code"], refused["started_at"]), ("RUN_ID_MISMATCH", None))
        self.assertEqual((await self.wait_state("busy", None))["running"][0]["step_number"], 1)
        first = await self.wire.response("queue", "record", run, 1)
        self.assertEqual((first["status"], len(first["data"]["rows"])), ("success", 20))
        self.assertNotIn("running", await self.wait_state("error", run))

    async def test_abort_stops_all_also_after_a_failure_ended_the_run(self) -> None:
        for fail_first, one, two in ((False, 1, 2), (True, 3, 4)):
            with self.subTest(fail_first=fail_first):
                run = new_run()
                await self.wire.call("start", run)
                await self.record(run, 1, one, points=600)
                await self.record(run, 2, two, points=600)
                await self.wait_for_log(f"EXEC record ch{one}")
                await self.wait_for_log(f"EXEC record ch{two}")
                if fail_first:
                    await self.record(run, 3, two)
                    await self.wire.response("queue", "record", run, 3)
                aborted = (await self.wire.call("end", run, params={"abort": True}))["data"]
                self.assertEqual([e["params"]["channel"] for e in aborted["aborted"]], [one, two])
                self.assertEqual(aborted.get("already_ended", False), fail_first)
                for step in (1, 2):
                    stopped = await self.wire.response("queue", "record", run, step)
                    self.assertEqual(stopped["code"], "COMMAND_CANCELLED")
                    self.assertIsNotNone(stopped["started_at"])
                self.assertNotIn("running", await self.wait_state("idle", None))

    async def test_estop_stops_all_and_discards_the_held_command(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.record(run, 1, 1, points=600)
        await self.record(run, 2, 2, points=600)
        await self.wire.queue("echo", run, 3, params={"message": "held"})
        await self.wait_for_log("EXEC record ch1")
        await self.wait_for_log("EXEC record ch2")
        await self.wire.call("estop")
        for step in (1, 2):
            self.assertEqual((await self.wire.response("queue", "record", run, step))["code"], "COMMAND_CANCELLED")
        self.assertEqual((await self.wire.response("queue", "echo", run, 3))["code"], "MACHINE_ESTOPPED")
        self.assertNotIn("EXEC echo", self.edge_log())

    async def test_pause_returns_the_held_command_and_resume_runs_it(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.record(run, 1, 1, points=10)
        await self.wire.queue("echo", run, 2, params={"message": "held"})
        await self.wait_for_log("EXEC record ch1")
        await self.wire.call("pause")
        self.assertEqual((await self.wire.response("queue", "record", run, 1))["status"], "success")
        await asyncio.sleep(0.5)
        self.assertNotIn("EXEC echo", self.edge_log())
        await self.wire.call("resume")
        self.assertEqual((await self.wire.response("queue", "echo", run, 2))["status"], "success")

    async def test_crash_reports_every_running_command_as_unknown(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        nc = await nats.connect(self.broker.url)
        subject, durable = f"puda.{self.machine_id}.cmd.response.queue", f"it_results_{self.machine_id}"
        sub = await nc.jetstream().pull_subscribe(
            subject, durable=durable, stream="RESPONSE_QUEUE",
            config=ConsumerConfig(durable_name=durable, filter_subject=subject, ack_policy="explicit"))
        try:
            await self.record(run, 1, 1, points=900)
            await self.record(run, 2, 2, points=900)
            await self.wire.queue("echo", run, 3, params={"message": "held"})
            await self.wait_for_log("EXEC record ch1")
            await self.wait_for_log("EXEC record ch2")
            await asyncio.sleep(0.5)
            self.edge.kill()
            self.edge.start()
            await self.wire.wait_online()
            results: dict[int, dict] = {}
            for _ in range(50):
                try:
                    for msg in await sub.fetch(10, timeout=1):
                        body = json.loads(msg.data)
                        results[body["command"]["step_number"]] = body["response"]
                        await msg.ack()
                except nats.errors.TimeoutError:
                    pass
                if len(results) == 3:
                    break
        finally:
            await nc.close()
        self.assertEqual({step: r["code"] for step, r in sorted(results.items())},
                         {1: "EXECUTION_ERROR", 2: "EXECUTION_ERROR", 3: "COMMAND_CANCELLED"})
        self.assertEqual(self.edge_log().count("EXEC record"), 2)
        self.assertNotIn("EXEC echo", self.edge_log())
