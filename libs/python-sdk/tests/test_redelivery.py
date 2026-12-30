"""At-most-once delivery decision table (§9.2) for the rows a broker cannot produce.

Each row is a delivery the edge must answer without running the command twice.
The crash, graceful-restart and broker-outage rows run on a real broker in
tests/integration/test_it_delivery.py.
"""
from __future__ import annotations

import asyncio
import unittest

from processor_fakes import FakeClient, FakeJetStream, FakeMsg
from processor_fakes import message as _message
from processor_fakes import success as _success

from puda.command_processor import CommandProcessor
from puda.models import CommandResponse, CommandResponseStatus, NATSMessage


class RedeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.events: list[str] = []
        self.client = FakeClient()
        self.client.js = FakeJetStream(self.events)
        self.processor = CommandProcessor(self.client)
        await self.processor.run_manager.start_run("run-1")
        self.runs: list[str] = []

    async def handler(self, message: NATSMessage) -> CommandResponse:
        self.runs.append(message.command.name)
        return CommandResponse(status=CommandResponseStatus.SUCCESS, data={"ok": True})

    def msg(self, **kw) -> FakeMsg:
        return FakeMsg(_message("move"), events=self.events, **kw)

    def only_response(self) -> dict:
        (response,) = self.client.js.responses()
        return response

    async def test_result_is_stored_before_the_ack(self) -> None:
        await self.processor.process_queue(self.msg(seq=7), self.handler)
        self.assertEqual(self.events, ["publish", "ack"])
        self.assertEqual(self.client.js.published[0][2], {"Nats-Msg-Id": "test-1:7"})

    async def test_ack_lost_after_the_result_resends_it_and_does_not_run_again(self) -> None:
        await self.processor.process_queue(self.msg(seq=7), self.handler)
        again = self.msg(seq=7, delivered=2)
        await self.processor.process_queue(again, self.handler)
        self.assertEqual(self.runs, ["move"])
        self.assertTrue(again.acked)
        first, second = self.client.js.published
        self.assertEqual((first[1], first[2]), (second[1], second[2]))  # same body and Nats-Msg-Id

    async def test_redelivery_with_no_previous_state_is_outcome_unknown(self) -> None:
        # Nothing on record: the edge cannot tell whether it ran, so it stays cautious.
        await self.processor.process_queue(self.msg(seq=9, delivered=2), self.handler)
        self.assertEqual(self.runs, [])
        response = self.only_response()
        self.assertEqual(response["code"], "EXECUTION_ERROR")
        self.assertIn("Outcome unknown", response["message"])

    async def test_redelivery_while_estopped_is_outcome_unknown(self) -> None:
        # The edge may have acted before it restarted; MACHINE_ESTOPPED would
        # tell the agent it never ran.
        await self.processor._immediate_estop(self.handler, _message("estop"))
        self.runs.clear()
        await self.processor.process_queue(self.msg(seq=9, delivered=2), self.handler)
        self.assertEqual(self.runs, [])
        response = self.only_response()
        self.assertEqual(response["code"], "EXECUTION_ERROR")
        self.assertIn("Outcome unknown", response["message"])

    async def test_redelivery_without_a_running_marker_is_skipped(self) -> None:
        # The previous edge put no running marker: it had not started this command
        # (it was NAKed on pause, or delivered to an expired pull).
        self.processor.set_previous_state({"state": "paused", "run_id": "run-1"})
        redelivered = self.msg(seq=9, delivered=2)
        await self.processor.process_queue(redelivered, self.handler)
        self.assertEqual(self.runs, [])
        self.assertTrue(redelivered.termed)
        self.assertEqual(self.only_response()["code"], "COMMAND_CANCELLED")

    async def test_command_without_command_id_is_refused(self) -> None:
        msg = FakeMsg(_message("move", command_id=""), seq=7)
        await self.processor.process_queue(msg, self.handler)
        self.assertEqual(self.runs, [])
        self.assertTrue(msg.termed)
        self.assertIn("header.command_id: required", self.only_response()["message"])
        self.assertEqual(self.processor.run_manager.get_active_run_id(), "run-1")

    async def test_every_command_in_the_previous_running_marker_is_outcome_unknown(self) -> None:
        def entry(command_id: str) -> dict:
            return {"name": "move", "params": {}, "step_number": 1, "run_id": "run-1", "command_id": command_id}

        both = [entry("id-1"), entry("id-2")]
        for running, command_id, code in (
            (both, "id-1", "EXECUTION_ERROR"),
            (both, "id-2", "EXECUTION_ERROR"),
            (both, "id-3", "COMMAND_CANCELLED"),  # behind them: never started
            ({"name": "move"}, "id-3", "EXECUTION_ERROR"),  # unreadable: stay cautious
        ):
            with self.subTest(running=running, command_id=command_id):
                await self.asyncSetUp()
                self.processor.set_previous_state({"state": "busy", "run_id": "run-1", "running": running})
                redelivered = FakeMsg(_message("move", command_id=command_id), seq=9, delivered=2)
                await self.processor.process_queue(redelivered, self.handler)
                self.assertEqual(self.runs, [])
                self.assertEqual(self.only_response()["code"], code)

    async def test_delivery_at_the_instant_of_pausing_goes_back_unanswered(self) -> None:
        await self.processor._immediate_pause(_message("pause"), _success)
        held = self.msg(seq=11)
        await asyncio.wait_for(self.processor.process_queue(held, self.handler), 1)
        self.assertEqual(self.runs, [])
        self.assertTrue(held.nakked)
        self.assertFalse(held.acked or held.termed)
        self.assertEqual(self.client.js.published, [])

        # Redelivered after resume, it runs normally.
        await self.processor._immediate_resume(_success, _message("resume"))
        again = self.msg(seq=11, delivered=2)
        await asyncio.wait_for(self.processor.process_queue(again, self.handler), 1)
        self.assertEqual(self.runs, ["move"])
        self.assertTrue(again.acked)


if __name__ == "__main__":
    unittest.main()
