"""Queued responses from an edge that does not echo command_id (§8.4).

Matching by the echoed command_id is covered on a broker by
tests/integration/test_it_run.py.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from puda.command_service import ResponseHandler
from puda.models import CommandRequest, MessageHeader, MessageType, NATSMessage


def _response(name: str, status: str, run_id: str = "run", step: int = 1) -> SimpleNamespace:
    message = NATSMessage(
        header=MessageHeader(protocol_version="1.0", message_type=MessageType.RESPONSE,
                             machine_id="first", user_id="u", username="u", run_id=run_id),
        command=CommandRequest(name=name, machine_id="first", step_number=step),
        response={"status": status},
    )
    return SimpleNamespace(subject="puda.first.cmd.response.queue",
                           data=message.model_dump_json().encode(), ack=AsyncMock(), nak=AsyncMock())


class ResponseMatchingTests(unittest.IsolatedAsyncioTestCase):
    async def test_edge_without_command_id_falls_back_to_run_step_and_name(self) -> None:
        handler = ResponseHandler(js=SimpleNamespace(), machine_id="first")
        home = handler.register_pending("id-home", "run", 1, "home")
        aspirate = handler.register_pending("id-asp", "run", 1, "aspirate_from")
        await handler._handle_message(_response("aspirate_from", "error"))
        self.assertFalse(home.is_set())
        self.assertTrue(aspirate.is_set())


if __name__ == "__main__":
    unittest.main()
