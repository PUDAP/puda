"""Two clients queue commands of one run with the same step: each gets its own result (§8.4)."""
from __future__ import annotations

import asyncio

from puda import CommandService
from puda.models import CommandRequest

from nats_harness import EdgeTestCase, new_run


class CommandIdTests(EdgeTestCase):
    async def test_concurrent_commands_with_the_same_step_get_their_own_results(self) -> None:
        # The rc2 field bug: home (success) and aspirate_from (fails) queued at
        # once in one run, both step 1; the failing one was reported success.
        run = new_run()
        await self.wire.call("start", run)
        clients = [CommandService(servers=[self.broker.url]) for _ in range(2)]
        for client in clients:
            await client.connect()
        try:
            hold = asyncio.create_task(clients[0].send_queue_command(
                request=CommandRequest(name="hold", machine_id=self.machine_id, step_number=1,
                                       params={"seconds": 2}),
                run_id=run, user_id="it", username="it", timeout=30,
            ))
            await self.wait_for_log("EXEC hold")
            fail = asyncio.create_task(clients[1].send_queue_command(
                request=CommandRequest(name="fail", machine_id=self.machine_id, step_number=1,
                                       params={"message": "no tip"}),
                run_id=run, user_id="it", username="it", timeout=30,
            ))
            held, failed = await asyncio.gather(hold, fail)
        finally:
            for client in clients:
                await client.disconnect()
        self.assertEqual((held.command.name, held.response.status), ("hold", "success"))
        self.assertEqual((failed.command.name, failed.response.status), ("fail", "error"))
        self.assertNotEqual(held.header.model_extra["command_id"], failed.header.model_extra["command_id"])
