"""Malformed and unexpected requests are answered when they can be correlated (D-6, §8.1, §14)."""
from __future__ import annotations

import asyncio
import json

from nats_harness import EdgeTestCase, new_run


class MalformedTests(EdgeTestCase):
    def _bad_envelope(self, run: str | None, step: int) -> bytes:
        envelope = self.wire.envelope("echo", run, step)
        envelope["header"]["message_type"] = "bogus"
        return json.dumps(envelope).encode()

    async def _update_responses(self, payload: bytes, window: float = 1.0) -> list[dict]:
        """Publish to the update subject and collect update.response for *window* seconds."""
        received: list[dict] = []

        async def collect(msg) -> None:
            received.append(json.loads(msg.data))

        prefix = f"puda.{self.machine_id}.update"
        sub = await self.wire.nc.subscribe(f"{prefix}.response", cb=collect)
        await self.wire.nc.publish(prefix, payload)
        await asyncio.sleep(window)
        await sub.unsubscribe()
        return received

    async def test_correlatable_malformed_queue_command_is_answered(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.wire.publish_raw("queue", self._bad_envelope(run, 1))
        response = await self.wire.response("queue", "echo", run, 1)
        self.assertEqual(response["code"], "EXECUTION_ERROR")
        self.assertIn("Invalid command envelope: header.message_type", response["message"])
        # The run survives and the queue keeps going.
        ok = await self.wire.run("echo", run, 2, params={"message": "next"})
        self.assertEqual(ok["status"], "success")

    async def test_correlatable_malformed_immediate_is_answered_without_error_state(self) -> None:
        await self.wire.publish_raw("immediate", self._bad_envelope("", 0))
        response = await self.wire.response("immediate", "echo", "", 0)
        self.assertEqual(response["code"], "EXECUTION_ERROR")
        self.assertEqual((await self.wire.state())["state"], "idle")

    async def test_immediate_command_needs_no_command_id(self) -> None:
        envelope = self.wire.envelope("echo", None, 0, params={"message": "hi"})
        del envelope["header"]["command_id"]
        reply = await self.wire.request_raw(json.dumps(envelope).encode())
        self.assertEqual(reply["response"]["status"], "success", reply)

    async def test_other_protocol_major_is_refused_and_never_runs(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        envelope = self.wire.envelope("echo", run, 1, params={"message": "future"})
        envelope["header"]["protocol_version"] = "2.0"
        await self.wire.publish_raw("queue", json.dumps(envelope).encode())
        response = await self.wire.response("queue", "echo", run, 1)
        self.assertEqual(response["code"], "EXECUTION_ERROR")
        self.assertIn("unsupported protocol version '2.0'", response["message"])
        start = self.wire.envelope("start", new_run(), 0)
        start["header"]["protocol_version"] = "2.0"
        reply = await self.wire.request_raw(json.dumps(start).encode())
        self.assertEqual(reply["response"]["code"], "EXECUTION_ERROR")
        self.assertEqual((await self.wire.state())["run_id"], run)
        self.assertNotIn("EXEC echo future", self.edge_log())

    async def test_uncorrelatable_payloads_are_handled(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.wire.publish_raw("queue", b"{not json")
        reply = await self.wire.request_raw(b"[1, 2]")
        self.assertEqual(reply["response"]["code"], "EXECUTION_ERROR")
        self.assertNotIn("header", reply)
        await asyncio.sleep(1)
        # Neither shows up on the response streams: no client could match them.
        self.assertEqual([r for r in self.wire.responses if r["command"]["name"] != "start"], [])
        self.assertEqual((await self.wire.state())["state"], "idle")
        self.assertEqual((await self.wire.run("echo", run, 1))["status"], "success")

    async def test_unknown_envelope_fields_are_echoed(self) -> None:
        # §8.1: fields from a newer minor are echoed unchanged in the response.
        run = new_run()
        await self.wire.call("start", run)
        envelope = self.wire.envelope("echo", run, 1, params={"message": "fwd"})
        envelope["header"]["trace_id"] = "t-1"
        envelope["command"]["timeout_s"] = 5
        envelope["origin"] = {"agent": "a"}
        await self.wire.publish_raw("queue", json.dumps(envelope).encode())
        self.assertEqual((await self.wire.response("queue", "echo", run, 1))["status"], "success")
        (echoed,) = self.wire.matching("queue", "echo", run, 1)
        self.assertEqual(echoed["header"]["trace_id"], "t-1")
        self.assertEqual(echoed["command"]["timeout_s"], 5)
        self.assertEqual(echoed["origin"], {"agent": "a"})

    async def test_malformed_update_request_is_answered(self) -> None:
        # §14: exactly one response, so the CLI fails fast instead of timing out.
        request = self.wire.envelope("update", "r-1", 0, params={"source_type": "git"})
        request["header"]["protocol_version"] = "2.0"
        (response,) = await self._update_responses(json.dumps(request).encode())
        self.assertEqual(response["header"]["run_id"], "r-1")
        self.assertEqual(response["header"]["message_type"], "response")
        self.assertEqual(response["response"]["code"], "EXECUTION_ERROR")
        self.assertIn("Invalid command envelope", response["response"]["message"])
        self.assertNotIn("Running git update", self.edge_log())

    async def test_uncorrelatable_update_request_is_dropped(self) -> None:
        self.assertEqual(await self._update_responses(b"not json"), [])
        self.assertEqual((await self.wire.state())["state"], "idle")
