"""Telemetry timing and the driver-thread stream contract (no broker).

Envelope shape is validated against telemetry.schema.json in
test_edge_protocol_spec.py.
"""
import asyncio
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from puda import command, data, publish_stream, tlm_stream
from puda.edge_nats_client import EdgeNatsClient
from puda.edge_runner import EdgeRunner, _execute_handler


class Driver:
    def __init__(self):
        self.weight_calls = 0
        self.result = {"g": 1.5}
        self.fail = False

    @command
    def move(self):
        return None

    @tlm_stream(interval=0.01)
    def weight(self):
        self.weight_calls += 1
        if self.fail:
            raise RuntimeError("scale unplugged")
        return self.result


def _client():
    client = EdgeNatsClient(["nats://localhost:4222"], "test-1")
    client._publish = AsyncMock(return_value=True)
    return client


class HeartbeatTests(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_right_away_then_every_five_seconds_and_after_reconnect(self):
        client = _client()
        clock = [100.0, 101.0, 104.999, 105.0, 106.0]
        with patch("puda.edge_nats_client.time.monotonic", side_effect=clock):
            for _ in range(4):
                await client.publish_heartbeat()
            client._reset_connection_state()
            await client.publish_heartbeat()
        self.assertEqual(client._publish.await_count, 3)  # 100, 105, after reconnect
        client._publish.assert_awaited_with(client.tlm_heartbeat, {})


class TlmStreamTests(unittest.IsolatedAsyncioTestCase):
    async def _run_streams(self, driver, seconds=0.06):
        client = _client()
        client.nc = MagicMock()
        runner = EdgeRunner(client, driver)
        runner._start_tlm_streams()
        await asyncio.sleep(seconds)
        await runner._stop_tlm_streams()
        return client, runner

    async def test_polling_publishes_at_interval(self):
        client, runner = await self._run_streams(Driver())
        weight = [c for c in client._publish.await_args_list
                  if c.args[0] == "puda.test-1.tlm.stream.weight"]
        self.assertGreaterEqual(len(weight), 3)
        self.assertEqual(weight[0].args[1], {"data": {"g": 1.5}})
        self.assertEqual(runner._tlm_stream_tasks, [])
        self.assertEqual(client.tlm_pos, "puda.test-1.tlm.stream.pos")

    async def test_none_and_errors_do_not_stop_the_stream(self):
        driver = Driver()
        driver.result = None
        client, _ = await self._run_streams(driver)
        self.assertNotIn("puda.test-1.tlm.stream.weight",
                         {c.args[0] for c in client._publish.await_args_list})
        self.assertGreater(driver.weight_calls, 1)

        driver = Driver()
        driver.fail = True
        with self.assertLogs("puda.edge_runner", level="ERROR") as logs:
            await self._run_streams(driver)
        self.assertGreater(driver.weight_calls, 2)
        self.assertEqual(len(logs.records), 1)  # logged once, not per tick

    async def test_threadsafe_publish_from_worker_thread(self):
        client = _client()
        client._loop = asyncio.get_running_loop()
        futures = []
        thread = threading.Thread(
            target=lambda: futures.append(client.publish_tlm_stream_threadsafe("w", {"g": 2}))
        )
        thread.start()
        thread.join()
        self.assertTrue(await asyncio.wrap_future(futures[0]))
        client._publish.assert_awaited_with("puda.test-1.tlm.stream.w", {"data": {"g": 2}})


class CommandStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_the_running_command_publishes(self):
        sent = []

        def record(channel):
            publish_stream(f"ch{channel}", {"rows": [1]})
            thread = threading.Thread(target=publish_stream, args=("other", {}))  # not the command's thread
            thread.start()
            thread.join()
            return channel

        publish = lambda name, data: sent.append((name, data))
        self.assertEqual(await _execute_handler(record, {"channel": 3}, publish=publish), 3)
        self.assertEqual(await _execute_handler(record, {"channel": 4}), 4)  # no publisher
        publish_stream("ch1", {})  # outside an edge
        self.assertEqual(sent, [("ch3", {"rows": [1]})])
        with self.assertRaises(ValueError):
            publish_stream("a.b", {})

    async def _published(self, handler, params):
        """(seconds since the start, stream, data) of each message while *handler* runs as a command."""
        client, sent, start = _client(), [], time.monotonic()

        async def record(name, data):
            sent.append((time.monotonic() - start, name, data))

        client.publish_tlm_stream = record
        message = MagicMock()
        message.header.run_id, message.header.model_extra = "r1", {"command_id": "c1"}
        message.command.name = "record"
        source = {"run_id": "r1", "command_id": "c1", "command": "record"}
        await EdgeRunner(client, Driver())._execute_publishing(message, handler, params, None)
        for _, _, sample in sent:
            self.assertEqual({key: sample.pop(key) for key in source}, source)
        return sent

    async def test_rows_are_joined_to_one_message_per_interval(self):
        @data(summary="x", stream="ch{channel}", stream_interval=0.2)
        def record(channel):
            for number in range(30):
                publish_stream(f"ch{channel}", {"columns": ["t"], "rows": [[number]]})
                publish_stream("other", {"rows": [[number]]})
                time.sleep(0.02)

        sent = await self._published(record, {"channel": 1})
        for stream in ("ch1", "other"):
            samples = [(at, sample["rows"]) for at, name, sample in sent if name == stream]
            self.assertEqual([row for _, rows in samples for row in rows], [[n] for n in range(30)])
            self.assertEqual(samples[0][1], [[0]])  # the first at once
            self.assertLessEqual(len(samples), 6)
            times = [at for at, _ in samples]
            # The last is what was left when the command ended.
            self.assertTrue(all(b - a >= 0.19 for a, b in zip(times, times[1:-1])), times)

    async def test_what_cannot_be_joined_is_sent_in_order(self):
        batch = [[2]]

        def record():
            publish_stream("a", {"columns": ["t"], "rows": [[1]]})
            publish_stream("a", {"columns": ["t"], "rows": batch})
            publish_stream("a", {"columns": ["t"], "rows": [[3]]})
            publish_stream("a", {"columns": ["v"], "rows": [[4]]})
            publish_stream("a", {"done": 1})

        sent = await self._published(record, {})
        self.assertEqual([sample for _, _, sample in sent], [
            {"columns": ["t"], "rows": [[1]]},
            {"columns": ["t"], "rows": [[2], [3]]},
            {"columns": ["v"], "rows": [[4]]},
            {"done": 1},
        ])
        self.assertEqual(batch, [[2]])  # the driver's own list is left alone

    async def test_rows_of_a_failed_command_are_sent(self):
        def record():
            publish_stream("a", {"rows": [1]})
            publish_stream("a", {"rows": [2]})
            raise RuntimeError("cable out")

        client = _client()
        message = MagicMock()
        message.header.model_extra = {"command_id": "c1"}
        with self.assertRaises(RuntimeError):
            await EdgeRunner(client, Driver())._execute_publishing(message, record, {}, None)
        self.assertEqual([c.args[1]["data"]["rows"] for c in client._publish.await_args_list], [[1], [2]])


if __name__ == "__main__":
    unittest.main()
