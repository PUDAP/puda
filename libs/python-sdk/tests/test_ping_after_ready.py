"""A pong means the edge is ready: ping is subscribed after everything else."""
import unittest
from unittest.mock import AsyncMock, MagicMock

from puda.command import command
from puda.edge_nats_client import EdgeNatsClient
from puda.edge_runner import EdgeRunner


class Driver:
    @command
    def move(self):
        return None


def recording_runner():
    client = EdgeNatsClient(["nats://localhost:4222"], "test-1")
    calls = []

    def record(name):
        async def fn(*args, **kwargs):
            calls.append(name)
        return fn

    for name in ("subscribe_ping", "subscribe_immediate", "subscribe_queue",
                 "publish_commands", "publish_state"):
        setattr(client, name, record(name))
    client.read_previous_state = AsyncMock(return_value=None)
    runner = EdgeRunner(client, Driver())
    runner.updater.subscribe = record("updater.subscribe")
    runner._run_main_loop = AsyncMock()
    runner._shutdown = AsyncMock()
    return client, runner, calls


class PingAfterReadyTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_answers_pings_last(self):
        _, runner, calls = recording_runner()
        await runner.run()
        self.assertEqual(calls[-1], "subscribe_ping")
        self.assertEqual(calls.count("subscribe_ping"), 1)
        for needed in ("subscribe_immediate", "subscribe_queue", "updater.subscribe",
                       "publish_commands", "publish_state"):
            self.assertIn(needed, calls[:-1])

    async def test_reconnect_after_close_answers_pings_last(self):
        client, runner, calls = recording_runner()
        client.nc = MagicMock(is_closed=True)
        client.connect = AsyncMock(return_value=True)
        self.assertTrue(await runner._ensure_connection())
        self.assertEqual(calls[-1], "subscribe_ping")
        self.assertIn("subscribe_immediate", calls)
        self.assertIn("publish_state", calls)


if __name__ == "__main__":
    unittest.main()
