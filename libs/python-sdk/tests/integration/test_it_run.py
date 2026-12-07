"""Run lifecycle on a real broker: start, queue, end, fail-stop, offline edges, matching."""
from __future__ import annotations

import asyncio
import json
import time

from nats.errors import NoRespondersError

from puda import CommandService
from puda.models import CommandRequest

from nats_harness import EdgeTestCase, new_run


class RunTests(EdgeTestCase):
    async def _pongs(self, subject: str, window: float = 1.0) -> list[dict]:
        """Pongs from this test's machine to a ping on *subject*."""
        inbox = self.wire.nc.new_inbox()
        replies: list[dict] = []

        async def collect(msg) -> None:
            replies.append(json.loads(msg.data))

        sub = await self.wire.nc.subscribe(inbox, cb=collect)
        await self.wire.nc.publish(subject, b"ping", reply=inbox)
        await asyncio.sleep(window)
        await sub.unsubscribe()
        return [r for r in replies if r.get("machine_id") == self.machine_id]

    async def test_run_lifecycle(self) -> None:
        run = new_run()
        self.assertEqual((await self.wire.call("start", run))["status"], "success")
        self.assertEqual((await self.wire.state())["run_id"], run)
        again = await self.wire.call("start", run)
        self.assertEqual((again["status"], again["data"]), ("success", {"already_started": True}))
        self.assertEqual((await self.wire.call("start", new_run()))["code"], "RUN_ID_MISMATCH")

        response = await self.wire.run("echo", run, 1, params={"message": "hi"})
        self.assertEqual(response["status"], "success")
        self.assertEqual(response["data"], {"message": "hi"})

        self.assertEqual((await self.wire.call("end", run))["status"], "success")
        state = await self.wire.state()
        self.assertEqual((state["state"], state["run_id"]), ("idle", None))

    async def test_direct_and_broadcast_ping_report_run_status(self) -> None:
        for subject in (f"puda.{self.machine_id}.cmd.ping", "puda.cmd.ping"):
            (pong,) = await self._pongs(subject)
            self.assertEqual((pong["status"], pong["run_status"]), ("pong", "idle"))
        run = new_run()
        await self.wire.call("start", run)
        await self.wire.queue("hold", run, 1, params={"seconds": 1})
        await self.wait_for_log("EXEC hold")
        reply = await self.wire.nc.request(f"puda.{self.machine_id}.cmd.ping", b"ping", timeout=2)
        self.assertEqual(json.loads(reply.data)["run_status"], "busy")
        await self.wire.response("queue", "hold", run, 1)

    async def test_queued_command_without_run_is_rejected(self) -> None:
        response = await self.wire.run("echo", new_run(), 1)
        self.assertEqual(response["code"], "RUN_ID_MISMATCH")

    async def test_failed_step_ends_the_run_and_the_next_step_never_runs(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.wire.queue("fail", run, 1, params={"message": "no tip"})
        await self.wire.queue("echo", run, 2, params={"message": "after-fail"})
        failed = await self.wire.response("queue", "fail", run, 1)
        self.assertEqual(failed["code"], "EXECUTION_ERROR")
        self.assertEqual((await self.wire.response("queue", "echo", run, 2))["code"], "RUN_ID_MISMATCH")
        state = await self.wire.state()  # §10: a failed command puts error + its run
        self.assertEqual((state["state"], state["run_id"]), ("error", run))
        self.assertNotIn("EXEC echo after-fail", self.edge_log())

    async def test_removed_verbs_are_unknown_and_keep_the_run(self) -> None:
        # end replaced complete with no alias; cancel was never a verb.
        run = new_run()
        await self.wire.call("start", run)
        for verb in ("cancel", "complete"):
            self.assertEqual((await self.wire.call(verb, run))["code"], "UNKNOWN_COMMAND", verb)
        self.assertEqual((await self.wire.state())["run_id"], run)

    async def test_reply_is_also_recorded_on_the_response_stream(self) -> None:
        run = new_run()
        reply = await self.wire.call("start", run)
        self.assertEqual(reply["status"], "success")
        self.assertEqual((await self.wire.response("immediate", "start", run))["status"], "success")


class OfflineTests(EdgeTestCase):
    """Immediate commands are request/reply: an offline edge gets nothing stale."""

    async def test_immediate_to_offline_edge_fails_fast_and_never_replays(self) -> None:
        self.edge.stop()
        stale = new_run()
        with self.assertRaises(NoRespondersError):
            await self.wire.call("start", stale, timeout=2)
        await self.wire.queue("echo", stale, 1, params={"message": "offline"})

        self.edge.start()
        await self.wire.wait_online()

        # The start never reached the edge, so the queued command has no run.
        queued = await self.wire.response("queue", "echo", stale, 1)
        self.assertEqual(queued["code"], "RUN_ID_MISMATCH")
        self.assertIsNone((await self.wire.state())["run_id"])
        self.assertNotIn("EXEC echo offline", self.edge_log())
        self.assertEqual((await self.wire.call("start", new_run()))["status"], "success")

    async def test_python_client_reports_offline_without_waiting(self) -> None:
        self.edge.stop()
        service = CommandService(servers=[self.broker.url])
        await service.connect()
        try:
            request = CommandRequest(name="start", step_number=0, machine_id=self.machine_id)
            started = asyncio.get_running_loop().time()
            reply = await service.send_immediate_command(
                request=request, run_id=new_run(), user_id="it", username="it", timeout=5
            )
            elapsed = asyncio.get_running_loop().time() - started
        finally:
            await service.disconnect()
            self.edge.start()
            await self.wire.wait_online()
        self.assertIsNone(reply)
        self.assertLess(elapsed, 2)


class CommandIdTests(EdgeTestCase):
    """Queued results are matched by header.command_id (§8.4)."""

    def _send(self, client: CommandService, run: str, name: str, params: dict):
        return asyncio.create_task(client.send_queue_command(
            request=CommandRequest(name=name, machine_id=self.machine_id, step_number=1, params=params),
            run_id=run, user_id="it", username="it", timeout=30,
        ))

    async def _clients(self, n: int) -> list[CommandService]:
        clients = [CommandService(servers=[self.broker.url]) for _ in range(n)]
        for client in clients:
            await client.connect()
            self.addAsyncCleanup(client.disconnect)
        return clients

    async def test_concurrent_commands_with_the_same_step_get_their_own_results(self) -> None:
        # The rc2 field bug: hold (success) and fail queued at once in one run,
        # both step 1; the failing one was reported success.
        run = new_run()
        await self.wire.call("start", run)
        first, second = await self._clients(2)
        hold = self._send(first, run, "hold", {"seconds": 2})
        await self.wait_for_log("EXEC hold")
        fail = self._send(second, run, "fail", {"message": "no tip"})
        held, failed = await asyncio.gather(hold, fail)
        self.assertEqual((held.command.name, held.response.status), ("hold", "success"))
        self.assertEqual((failed.command.name, failed.response.status), ("fail", "error"))
        self.assertNotEqual(held.header.model_extra["command_id"], failed.header.model_extra["command_id"])

    async def test_stored_command_is_deduplicated_by_its_command_id(self) -> None:
        run = new_run()
        await self.wire.call("start", run)
        await self.wire.call("pause", "")  # the command stays in the stream
        (client,) = await self._clients(1)
        sent = self._send(client, run, "echo", {"message": "stored"})
        subject = f"puda.{self.machine_id}.cmd.queue"
        deadline = time.monotonic() + 5
        while True:
            try:
                stored = await self.wire.js.get_last_msg("COMMAND_QUEUE", subject)
                break
            except Exception:
                if time.monotonic() > deadline:
                    raise
                await asyncio.sleep(0.1)
        command_id = json.loads(stored.data)["header"]["command_id"]
        self.assertEqual(stored.headers["Nats-Msg-Id"], command_id)
        await self.wire.call("resume", "")
        result = await sent
        self.assertEqual(result.header.model_extra["command_id"], command_id)
