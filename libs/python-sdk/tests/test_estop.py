"""Emergency stop races and failures that a real broker cannot produce (§9.6).

The plain estop path (latch, cancelled command, discarded backlog) is covered
by tests/integration/test_it_stop.py and test_it_pause.py.
"""
from __future__ import annotations

import unittest

from processor_fakes import FakeClient
from processor_fakes import failure as _failure
from processor_fakes import message as _message
from processor_fakes import success as _success

from puda.command import command, hook
from puda.command_processor import CommandProcessor
from puda.edge_nats_client import EdgeNatsClient
from puda.edge_runner import EdgeRunner
from puda.models import (
    CommandResponse,
    CommandResponseCode,
    CommandResponseStatus,
    ImmediateCommand,
    MachineState,
)


class CountingDriver:
    def __init__(self) -> None:
        self.moves = 0

    @command
    def move(self) -> None:
        self.moves += 1

    @hook
    def estop(self) -> None:
        return None


async def _telemetry() -> None:
    return None


class ProcessorEstopTests(unittest.IsolatedAsyncioTestCase):
    async def test_latch_holds_when_driver_estop_fails(self) -> None:
        processor = CommandProcessor(FakeClient())
        response = await processor._immediate_estop(_failure, _message("estop"))
        self.assertEqual(response.status, CommandResponseStatus.ERROR)
        self.assertTrue(processor.is_estopped)

    async def test_latched_until_a_successful_reset(self) -> None:
        client = FakeClient()
        processor = CommandProcessor(client)
        await processor._immediate_estop(_success, _message("estop"))

        resume = await processor._immediate_resume(_success, _message("resume"))
        self.assertEqual(resume.code, CommandResponseCode.MACHINE_ESTOPPED)
        await processor._immediate_pause(_message("pause"), _success)
        failed = await processor._immediate_reset(_failure, _message("reset"))
        self.assertEqual(failed.status, CommandResponseStatus.ERROR)
        self.assertTrue(processor.is_estopped)
        # Every state publish reports estopped while latched.
        self.assertEqual({s["state"] for s in client.states}, {MachineState.ESTOPPED})

        await processor._immediate_reset(_success, _message("reset"))
        self.assertFalse(processor.is_estopped)
        self.assertEqual(client.states[-1]["state"], MachineState.IDLE)

    async def test_runner_publishes_estopped_while_latched(self) -> None:
        client = EdgeNatsClient(["nats://localhost:4222"], "test-1")
        runner = EdgeRunner(client, CountingDriver(), _telemetry)
        published: list[dict] = []

        async def capture(payload: dict) -> None:
            published.append(payload)

        client.publish_state = capture  # type: ignore[method-assign]
        client.commands._is_estopped = True
        await runner._publish_state(MachineState.IDLE)
        await runner._publish_state(MachineState.OFFLINE)
        self.assertEqual(
            [p["state"] for p in published], [MachineState.ESTOPPED, MachineState.OFFLINE]
        )

    async def test_failing_driver_reset_clears_the_run_and_reports_error(self) -> None:
        client = FakeClient()
        processor = CommandProcessor(client)
        await processor.run_manager.start_run("run-1")

        response = await processor._immediate_reset(_failure, _message("reset"))

        self.assertEqual(response.code, CommandResponseCode.EXECUTION_ERROR)
        self.assertIsNone(processor.run_manager.get_active_run_id())
        self.assertEqual(client.states, [{"state": MachineState.ERROR, "run_id": None}])


class StopDuringBusyPutTests(unittest.IsolatedAsyncioTestCase):
    async def _stop_during_busy_put(self, stop: str) -> tuple[CountingDriver, CommandResponse]:
        """Run a queued move whose busy-state put yields to an estop or abort (§9.6 step 1)."""
        driver = CountingDriver()
        client = EdgeNatsClient(["nats://localhost:4222"], "test-1")
        runner = EdgeRunner(client, driver, _telemetry)
        processor = client.commands
        await processor.run_manager.start_run("run-1")

        async def put(payload: dict) -> None:
            if payload["state"] == MachineState.BUSY and processor._running[0]["stopped_by"] is None:
                verb = ImmediateCommand.ESTOP if stop == "estop" else ImmediateCommand.END
                params = {"abort": True} if stop == "abort" else None
                await processor._dispatch_immediate(
                    verb, "run-1", _message(verb.value, params=params), runner._handle_immediate
                )

        client.publish_state = put  # type: ignore[method-assign]
        processor._running = [{"name": "move", "params": {}, "step_number": 1, "run_id": "run-1", "command_id": "id-1",
                              "concurrent": False,
                               "started": 0.0, "started_at": "2026-12-31T00:00:00.000000000Z",
                               "called": False, "stopped_by": None, "returned": False}]
        response = await runner._handle_execute(_message("move"))
        return driver, response

    async def test_stop_during_busy_put_keeps_the_command_from_starting(self) -> None:
        for stop in ("estop", "abort"):
            with self.subTest(stop=stop):
                driver, response = await self._stop_during_busy_put(stop)
                self.assertEqual(driver.moves, 0)
                self.assertEqual(response.code, CommandResponseCode.COMMAND_CANCELLED)


if __name__ == "__main__":
    unittest.main()
