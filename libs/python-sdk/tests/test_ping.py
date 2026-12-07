"""Pong contents that a broker test cannot reach, and "a pong means ready".

Broker-level ping behaviour (direct and broadcast, one pong per edge, run_status)
is covered by tests/integration; the pong shape by test_edge_protocol_spec.py.
"""
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from puda import command, tlm_stream
from puda.edge_nats_client import EdgeNatsClient
from puda.edge_runner import EdgeRunner
from puda.host_addresses import HostAddresses


class Driver:
    @command
    def move(self):
        return None

    @tlm_stream(interval=0.25)
    def weight(self):
        """Mass in grams.

        Not advertised.
        """
        return {"g": 1.5}

    @tlm_stream(interval=3.0, name="pos")
    def position(self):
        return {"x": 0.0}


class FakeNATS:
    def __init__(self):
        self.callbacks = {}
        self.flush = AsyncMock()

    async def subscribe(self, subject, cb):
        self.callbacks[subject] = cb
        return MagicMock(unsubscribe=AsyncMock())


async def _pong(client: EdgeNatsClient) -> dict:
    client.nc = FakeNATS()
    await client.subscribe_ping()
    msg = MagicMock(data=b"ping", subject=client.ping, reply="_INBOX.test", respond=AsyncMock())
    await client.nc.callbacks[client.ping](msg)
    return json.loads(msg.respond.await_args.args[0])


class PongTests(unittest.IsolatedAsyncioTestCase):
    async def test_pong_lists_declared_tlm_streams(self):
        client = EdgeNatsClient(["nats://localhost:4222"], "test-1")
        EdgeRunner(client, Driver())
        with patch("puda.edge_nats_client.discover_host_addresses", return_value=HostAddresses()):
            streams = {s["name"]: s for s in (await _pong(client))["tlm_streams"]}
        self.assertEqual(streams["weight"], {
            "name": "weight",
            "subject": "puda.test-1.tlm.stream.weight",
            "interval": 0.25,
            "description": "Mass in grams.",
        })
        self.assertIsNone(streams["pos"]["description"])

    async def test_pong_survives_host_address_discovery_failure(self):
        client = EdgeNatsClient(["nats://localhost:4222"], "test-1")
        with patch("puda.edge_nats_client.discover_host_addresses",
                   side_effect=RuntimeError("tailscale down")):
            payload = await _pong(client)
        self.assertEqual(payload["status"], "pong")
        self.assertNotIn("local_ip", payload)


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
    async def test_pings_are_answered_last_on_startup_and_reconnect(self):
        # The CLI and wait_online treat a pong as "ready".
        needed = ("subscribe_immediate", "subscribe_queue", "publish_commands", "publish_state")
        client, runner, calls = recording_runner()
        await runner.run()
        self.assertEqual(calls[-1], "subscribe_ping")
        self.assertEqual(calls.count("subscribe_ping"), 1)
        for name in (*needed, "updater.subscribe"):
            self.assertIn(name, calls[:-1])

        calls.clear()
        client.nc = MagicMock(is_closed=True)
        client.connect = AsyncMock(return_value=True)
        self.assertTrue(await runner._ensure_connection())
        self.assertEqual(calls[-1], "subscribe_ping")
        self.assertIn("subscribe_immediate", calls)
        self.assertIn("publish_state", calls)


if __name__ == "__main__":
    unittest.main()
