"""Queued responses are matched by the echoed header.command_id (§8.4)."""
from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from puda.command_service import CommandService, ResponseHandler
from puda.models import CommandRequest, MessageHeader, MessageType, NATSMessage


def _response(name: str, status: str, command_id: str | None, run_id: str = "run", step: int = 1) -> SimpleNamespace:
    extra = {"command_id": command_id} if command_id else {}
    message = NATSMessage(
        header=MessageHeader(protocol_version="1.0", message_type=MessageType.RESPONSE, machine_id="first",
                             user_id="u", username="u", run_id=run_id, **extra),
        command=CommandRequest(name=name, machine_id="first", step_number=step),
        response={"status": status},
    )
    return SimpleNamespace(subject="puda.first.cmd.response.queue", data=message.model_dump_json().encode(),
                           ack=AsyncMock(), nak=AsyncMock())


class ResponseMatchingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.handler = ResponseHandler(js=SimpleNamespace(), machine_id="first")

    async def test_same_run_and_step_are_told_apart_by_command_id(self) -> None:
        # The rc2 field bug: home and aspirate_from in one run, both step 1.
        home = self.handler.register_pending("id-home", "run", 1, "home")
        aspirate = self.handler.register_pending("id-asp", "run", 1, "aspirate_from")
        await self.handler._handle_message(_response("home", "success", "id-home"))
        self.assertTrue(home.is_set())
        self.assertFalse(aspirate.is_set())
        await self.handler._handle_message(_response("aspirate_from", "error", "id-asp"))
        self.assertEqual(self.handler.get_response("id-asp").response.status, "error")
        self.assertEqual(self.handler.get_response("id-home").response.status, "success")

    async def test_unknown_command_id_is_not_delivered(self) -> None:
        mine = self.handler.register_pending("id-mine", "run", 1, "home")
        msg = _response("home", "success", "id-someone-else")
        await self.handler._handle_message(msg)
        self.assertFalse(mine.is_set())
        msg.ack.assert_awaited()

    async def test_edge_without_command_id_falls_back_to_run_step_and_name(self) -> None:
        home = self.handler.register_pending("id-home", "run", 1, "home")
        aspirate = self.handler.register_pending("id-asp", "run", 1, "aspirate_from")
        await self.handler._handle_message(_response("aspirate_from", "error", None))
        self.assertFalse(home.is_set())
        self.assertTrue(aspirate.is_set())


class SendQueueCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_carries_command_id_and_msg_id(self) -> None:
        service = CommandService.__new__(CommandService)
        published = []
        handler = ResponseHandler(js=SimpleNamespace(), machine_id="first")

        async def publish(subject, payload, headers=None):
            published.append((json.loads(payload), headers))
            envelope = json.loads(payload)
            envelope["header"]["message_type"] = "response"
            envelope["response"] = {"status": "success"}
            data = json.dumps(envelope).encode()
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(handler._handle_message(
                SimpleNamespace(subject=subject, data=data, ack=AsyncMock(), nak=AsyncMock()))))

        service._connected = True
        service.js = SimpleNamespace(publish=publish)
        service.encryption = handler.encryption
        service._get_response_handler = AsyncMock(return_value=handler)
        result = await service.send_queue_command(
            request=CommandRequest(name="home", machine_id="first", step_number=1),
            run_id="run", user_id="u", username="u", timeout=5,
        )
        (envelope, headers), = published
        command_id = envelope["header"]["command_id"]
        self.assertEqual(headers, {"Nats-Msg-Id": command_id})
        self.assertEqual(result.header.model_extra["command_id"], command_id)
        self.assertEqual(handler._pending_responses, {})


if __name__ == "__main__":
    unittest.main()
