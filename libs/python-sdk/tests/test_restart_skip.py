"""After an edge restart, commands queued before it are skipped, not run (§9.2 rows 0b, 0c, 5)."""
from __future__ import annotations

import json
import unittest

from processor_fakes import FakeClient, FakeJetStream, FakeMsg, failure, success
from processor_fakes import message as _message

from puda.command_processor import CommandProcessor
from puda.edge_nats_client import EdgeNatsClient
from puda.models import CommandResponse, CommandResponseStatus, NATSMessage


class RestartSkipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.events: list[str] = []
        self.client = FakeClient()
        self.client.js = FakeJetStream(self.events)
        self.processor = CommandProcessor(self.client)
        self.runs: list[str] = []

    async def handler(self, message: NATSMessage) -> CommandResponse:
        self.runs.append(message.command.name)
        return CommandResponse(status=CommandResponseStatus.SUCCESS)

    def msg(self, name: str = "move", run_id: str = "run-1", **kw) -> FakeMsg:
        return FakeMsg(_message(name, run_id=run_id), events=self.events, **kw)

    async def test_redelivered_command_that_never_ran_is_skipped(self) -> None:
        # The previous edge put no running marker: it had not started this command
        # (it was NAKed on pause, or delivered to an expired pull).
        self.processor.set_previous_state({"state": "paused", "run_id": "run-1"})
        redelivered = self.msg(seq=9, delivered=2)
        await self.processor.process_queue(redelivered, self.handler)
        self.assertEqual(self.runs, [])
        self.assertTrue(redelivered.termed)
        (response,) = self.client.js.responses()
        self.assertEqual(response["code"], "COMMAND_CANCELLED")
        self.assertIn("Skipped", response["message"])
        self.assertIn("not run", response["message"])

    async def test_redelivered_command_that_was_running_is_outcome_unknown(self) -> None:
        self.processor.set_previous_state({
            "state": "busy", "run_id": "run-1",
            "running": {"run_id": "run-1", "step_number": 1, "name": "move", "stream_seq": 9},
        })
        await self.processor.process_queue(self.msg(seq=9, delivered=2), self.handler)
        await self.processor.process_queue(self.msg(seq=10, delivered=2), self.handler)
        self.assertEqual(self.runs, [])
        unknown, skipped = self.client.js.responses()
        self.assertEqual(unknown["code"], "EXECUTION_ERROR")
        self.assertIn("Outcome unknown", unknown["message"])
        self.assertEqual(skipped["code"], "COMMAND_CANCELLED")

    async def test_previous_state_unreadable_keeps_outcome_unknown(self) -> None:
        # No previous state on record: the edge cannot tell, so it stays cautious.
        await self.processor.process_queue(self.msg(seq=9, delivered=2), self.handler)
        (response,) = self.client.js.responses()
        self.assertEqual(response["code"], "EXECUTION_ERROR")
        self.assertIn("Outcome unknown", response["message"])

    async def test_queued_command_of_the_run_active_before_restart_is_skipped(self) -> None:
        self.processor.set_previous_state({"state": "idle", "run_id": "run-1"})
        msg = self.msg(seq=11)
        await self.processor.process_queue(msg, self.handler)
        self.assertEqual(self.runs, [])
        (response,) = self.client.js.responses()
        self.assertEqual(response["code"], "COMMAND_CANCELLED")
        self.assertIn("edge restarted", response["message"])
        self.assertIn("run-1", response["message"])

    async def test_running_marker_names_the_command_while_it_runs(self) -> None:
        await self.processor.run_manager.start_run("run-1")
        seen = []

        async def handler(message: NATSMessage) -> CommandResponse:
            seen.append(self.processor.running_marker())
            return await success(message)

        await self.processor.process_queue(self.msg(seq=12), handler)
        self.assertEqual(seen, [{"run_id": "run-1", "step_number": 1, "name": "move", "stream_seq": 12}])
        self.assertIsNone(self.processor.running_marker())


class RunEndedMessageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = FakeClient()
        self.processor = CommandProcessor(self.client)
        await self.processor.run_manager.start_run("run-1")

    async def _next_error(self) -> dict:
        await self.processor.process_queue(FakeMsg(_message("move", step_number=2), seq=21), success)
        return self.client.js.responses()[-1]

    async def test_after_a_failed_command_the_error_names_the_failed_step(self) -> None:
        await self.processor.process_queue(FakeMsg(_message("aspirate"), seq=20), failure)
        response = await self._next_error()
        self.assertEqual(response["code"], "RUN_ID_MISMATCH")
        self.assertNotIn("Send START", response["message"])
        self.assertIn("run-1 ended", response["message"])
        self.assertIn("step 1 (aspirate) failed", response["message"])
        self.assertIn("not run", response["message"])

    async def test_after_reset_the_error_says_reset(self) -> None:
        await self.processor._immediate_reset(success, _message("reset"))
        response = await self._next_error()
        self.assertIn("run-1 ended", response["message"])
        self.assertIn("reset", response["message"])

    async def test_unknown_run_says_it_was_never_started_here(self) -> None:
        await self.processor._immediate_complete("run-1", _message("complete"), success)
        await self.processor.process_queue(FakeMsg(_message("move", run_id="run-x"), seq=22), success)
        response = self.client.js.responses()[-1]
        self.assertEqual(response["code"], "RUN_ID_MISMATCH")
        self.assertIn("run-x", response["message"])
        self.assertIn("not run", response["message"])
        self.assertNotIn("Send START", response["message"])


class PreviousStateReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_state_put_carries_the_running_marker(self) -> None:
        client = EdgeNatsClient(["nats://localhost:4222"], "test-1")
        puts = []

        class KV:
            async def put(self, key, value):
                puts.append(json.loads(value))

        client.kv_state = KV()
        client.commands._running = {"run_id": "r", "step_number": 3, "name": "home", "seq": 5,
                                    "started": 0.0, "stopped_by": None}
        await client.publish_state({"state": "busy", "run_id": "r"})
        client.commands._running = None
        await client.publish_state({"state": "idle", "run_id": "r"})
        self.assertEqual(puts[0]["running"], {"run_id": "r", "step_number": 3, "name": "home", "stream_seq": 5})
        self.assertNotIn("running", puts[1])


if __name__ == "__main__":
    unittest.main()
