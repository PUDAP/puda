"""Stopping on a real broker: estop, end and end --abort, drivers without hooks."""
from __future__ import annotations

import asyncio
import json
import time

from nats_harness import EdgeTestCase, new_run


class EstopTests(EdgeTestCase):
    async def test_estop_latches_until_reset(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.wire.queue("hold", run, 1, params={"seconds": 10})
        await self.wait_for_log("EXEC hold")

        self.assertEqual((await self.wire.call("estop", run))["status"], "success")
        self.assertEqual((await self.wire.response("queue", "hold", run, 1))["code"], "COMMAND_CANCELLED")
        self.assertEqual((await self.wire.state())["state"], "estopped")
        self.assertEqual((await self.wire.call("start", new_run()))["code"], "MACHINE_ESTOPPED")

        reset = await self.wire.call("reset", "")
        self.assertEqual((reset["status"], reset["data"]["reset"]), ("success", True))
        self.assertEqual((await self.wire.state())["state"], "idle")

    async def test_estop_is_not_delayed_by_end_abort(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.wire.queue("stuck", run, 1, params={"seconds": 8})
        await self.wait_for_log("EXEC stuck")
        abort = asyncio.create_task(self.wire.call("end", run, params={"abort": True}, timeout=20))
        await asyncio.sleep(0.3)
        started = time.monotonic()
        estop = await self.wire.call("estop", timeout=20)
        elapsed = time.monotonic() - started
        await abort
        self.assertEqual(estop["status"], "success")
        self.assertLess(elapsed, 1.0, f"estop took {elapsed:.1f}s")
        await self.wire.call("reset")


class HookTests(EdgeTestCase):
    async def test_catalog_lists_hooks_separately(self) -> None:
        kv = await self.wire.js.key_value("MACHINE_COMMANDS")
        payload = json.loads((await kv.get(self.machine_id)).value)
        self.assertEqual(payload["hooks"], ["abort", "estop", "pause", "reset", "resume", "shutdown"])
        names = {entry["name"] for entry in payload["catalog"]}
        self.assertLessEqual({"echo", "fail", "hold", "stuck"}, names)
        self.assertFalse(names & set(payload["hooks"]))

    async def test_queued_hook_is_rejected_and_ends_the_run(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        response = await self.wire.run("pause", run, 1)
        self.assertEqual(response["code"], "EXECUTION_ERROR")
        self.assertIn("use puda machine pause", response["message"])
        self.assertEqual((await self.wire.state())["state"], "error")


class EndTests(EdgeTestCase):
    async def test_end_refused_while_running_then_abort(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.wire.queue("hold", run, 1, params={"seconds": 30})
        await self.wire.queue("echo", run, 2, params={"message": "behind"})
        await self.wait_for_log("EXEC hold")

        self.assertEqual((await self.wire.call("end", new_run()))["code"], "RUN_ID_MISMATCH")
        refused = await self.wire.call("end", run)
        self.assertEqual(refused["code"], "EXECUTION_LOCKED")
        (running,) = refused["data"]["running"]
        self.assertEqual((running["name"], running["params"]), ("hold", {"seconds": 30}))
        self.assertEqual(refused["data"]["queued"], 1)

        aborted = await self.wire.call("end", run, step=1, params={"abort": True})
        self.assertEqual(aborted["status"], "success")
        (stopped,) = aborted["data"]["aborted"]
        self.assertEqual((stopped["name"], stopped["command_id"]), ("hold", running["command_id"]))
        self.assertTrue(aborted["data"]["driver_abort"])
        self.assertNotIn("finished", aborted["data"])
        self.assertEqual(aborted["data"]["queued"], 1)
        self.assertEqual((await self.wire.response("queue", "hold", run, 1))["code"], "COMMAND_CANCELLED")
        self.assertEqual((await self.wire.response("queue", "echo", run, 2))["code"], "RUN_ID_MISMATCH")
        self.assertIn("EXEC abort", self.edge_log())
        state = await self.wire.state()
        self.assertEqual((state["state"], state["run_id"]), ("idle", None))

        again = await self.wire.call("end", run, step=2)
        self.assertEqual(again["data"], {"already_ended": True})

    async def test_next_command_waits_for_the_aborted_driver_call(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.wire.queue("stuck", run, 1, params={"seconds": 6})
        await self.wait_for_log("EXEC stuck")
        await self.wire.call("end", run, params={"abort": True}, timeout=20)
        run2 = new_run()
        await self.wire.call("start", run2)
        await self.wire.queue("echo", run2, 1, params={"message": "next"})
        await self.wire.response("queue", "echo", run2, 1, timeout=20)
        log = self.edge_log()
        self.assertLess(log.index("DONE stuck"), log.index("EXEC echo next"), "next command overlapped the hung call")


class MinimalDriverTests(EdgeTestCase):
    """A driver without lifecycle hooks still pauses, resumes, resets and aborts."""

    driver = "minimal"

    async def test_missing_lifecycle_hooks_succeed(self) -> None:
        kv = await self.wire.js.key_value("MACHINE_COMMANDS")
        self.assertEqual(json.loads((await kv.get(self.machine_id)).value)["hooks"], [])
        run = new_run()
        await self.wire.call("start", run)
        self.assertEqual((await self.wire.call("pause", ""))["status"], "success")
        state = await self.wire.state()
        self.assertEqual((state["state"], state["run_id"]), ("paused", run))
        self.assertEqual((await self.wire.call("resume", ""))["status"], "success")
        self.assertEqual((await self.wire.call("reset", ""))["status"], "success")
        state = await self.wire.state()
        self.assertEqual((state["state"], state["run_id"]), ("idle", None))
        # Paused with no run: the header's "" is not reported as a run_id.
        await self.wire.call("pause", "")
        state = await self.wire.state()
        self.assertEqual((state["state"], state["run_id"]), ("paused", None))

    async def test_missing_estop_halts_the_queue_and_reports_no_hardware_stop(self) -> None:
        response = await self.wire.call("estop", new_run())
        self.assertEqual((response["status"], response["data"]), ("success", {"hardware_stop": False}))
        self.assertEqual((await self.wire.state())["state"], "estopped")

    async def test_abort_returns_at_once_and_answers_the_command_when_it_returns(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.wire.queue("hold", run, 1, params={"seconds": 3})
        await asyncio.sleep(0.5)
        started = time.monotonic()
        aborted = await self.wire.call("end", run, params={"abort": True})
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(aborted["status"], "success")
        self.assertFalse(aborted["data"]["driver_abort"])
        # The run is over but the driver call is not: busy with no run.
        state = await self.wire.state()
        self.assertEqual((state["state"], state["run_id"]), ("busy", None))
        self.assertEqual(self.wire.matching("queue", "hold", run, 1), [])
        self.assertEqual((await self.wire.response("queue", "hold", run, 1))["code"], "COMMAND_CANCELLED")
        self.assertLess(started + 2.0, time.monotonic())
        state = await self.wire.state()
        self.assertEqual((state["state"], state["run_id"]), ("idle", None))
