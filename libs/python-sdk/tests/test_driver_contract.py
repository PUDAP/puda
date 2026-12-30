"""Driver-author contract: what EdgeRunner finds on a driver and what it refuses.

Only ``@command`` methods are remotely callable or listed; lifecycle hooks are
marked ``@hook``; ``@machine_state``, ``@tlm_stream`` and the class docstring are
discovered once at startup. Catalog shape is checked against the spec in
test_edge_protocol_spec.py.
"""
from __future__ import annotations

import unittest
import unittest.mock

from processor_fakes import message

from puda import LifecycleHookError, hook, machine_state, tlm_stream
from puda.command import (
    command,
    data,
    get_safety,
    iter_command_methods,
    resolve_command_names,
    resolve_hook_names,
    safety,
)
from puda.edge_nats_client import EdgeNatsClient
from puda.edge_runner import EdgeRunner, _validate_handler, machine_description
from puda.models import CommandResponseCode, CommandResponseStatus
from puda.tlm_stream import iter_tlm_stream_methods


class SerialDevice:
    def connect(self) -> None:
        """Open the serial port."""

    def read(self) -> str:
        return ""

    def write(self, data: str) -> bool:
        return True

    def start_stream(self) -> None:
        """Start streaming serial data."""


class BioShake(SerialDevice):
    """Shaker with a heated plate.

    Extra paragraphs stay local to the driver and are not advertised.
    """

    @command
    def shake(self, speed: int, duration: int) -> None:
        """Shake at speed RPM for duration seconds."""

    @command
    def home(self) -> None:
        """Move to the home position."""

    @safety(summary="Not a remote command.")
    def heat(self) -> None:
        pass

    def get_position(self) -> dict[str, float]:
        return {"speed": 0.0}


class PlainDriver(SerialDevice):
    def shake(self) -> None:
        pass


class HookDriver:
    @command
    def move(self) -> None:
        """Move."""

    @hook
    def pause(self) -> None:
        pass


class HookCommandDriver:
    @hook
    @command
    def reset(self) -> None:
        """Reset."""


class UndecoratedHookDriver:
    @command
    def move(self) -> None:
        """Move."""

    def estop(self) -> None:
        pass


class VendorSdk:
    def reset(self) -> None:
        """A vendor method that happens to have a hook's name."""


class VendorDriver(VendorSdk, HookDriver):
    pass


class StatefulDriver(HookDriver):
    def __init__(self) -> None:
        self.homed = True

    @machine_state
    def snapshot(self) -> dict:
        return {"homed": self.homed}


class TwoStates(HookDriver):
    @machine_state
    def a(self) -> dict:
        return {}

    @machine_state
    def b(self) -> dict:
        return {}


class StreamDriver(HookDriver):
    @tlm_stream(interval=0.01)
    def weight(self) -> dict:
        return {"g": 1.5}

    @command
    @tlm_stream(interval=3.0, name="pos")
    def get_position(self) -> dict:
        return {"x": 0.0}


def _client(**kwargs) -> EdgeNatsClient:
    return EdgeNatsClient(["nats://localhost:4222"], "test-1", **kwargs)


def _runner(driver: object, **kwargs) -> EdgeRunner:
    return EdgeRunner(_client(), driver, **kwargs)


class CommandAllowlistTests(unittest.TestCase):
    def test_only_decorated_commands_are_callable_or_listed(self) -> None:
        driver = BioShake()
        allowed = resolve_command_names(driver)
        self.assertEqual(allowed, frozenset({"shake", "home"}))
        self.assertEqual([name for name, _ in iter_command_methods(driver)], ["home", "shake"])
        for name in ("write", "read", "connect", "start_stream", "get_position", "heat", "_x"):
            handler, error = _validate_handler(driver, name, allowed)
            self.assertIsNone(handler, name)
            self.assertEqual(error.code, CommandResponseCode.UNKNOWN_COMMAND, name)
        handler, error = _validate_handler(driver, "shake", allowed)
        self.assertTrue(callable(handler))
        self.assertIsNone(error)

    def test_undecorated_driver_is_refused(self) -> None:
        driver = PlainDriver()
        handler, error = _validate_handler(driver, "shake", frozenset())
        self.assertIsNone(handler)
        self.assertEqual(error.status, CommandResponseStatus.ERROR)
        with self.assertRaises(RuntimeError):
            EdgeRunner(nats_client=unittest.mock.Mock(), machine_driver=driver,
                       telemetry_handler=unittest.mock.AsyncMock())


class DecoratorTests(unittest.TestCase):
    def test_either_decorator_order_works(self) -> None:
        @safety(summary="Home before jogging.")
        @command
        def jog(self) -> None:
            pass

        self.assertTrue(jog.__puda_command__)
        self.assertEqual(get_safety(jog).summary, "Home before jogging.")

    def test_invalid_decorator_arguments_are_rejected(self) -> None:
        cases = [
            (TypeError, lambda: safety(lambda self: None)),  # bare @safety
            (TypeError, lambda: safety("positional summary")),
            (TypeError, lambda: safety(summary="ok", extra=True)),
            (ValueError, lambda: safety(summary="   ")),
            (TypeError, lambda: data("positional summary")),
            (TypeError, lambda: data(summary="ok", extra=True)),
            (ValueError, lambda: data(summary="   ")),
            (TypeError, lambda: data(summary="ok", uses="not a list")),
            (TypeError, lambda: data(summary="ok", stream=1)(lambda channel: None)),
            (ValueError, lambda: data(summary="ok", stream="a.b")(lambda channel: None)),
            (ValueError, lambda: data(summary="ok", stream="ch{chanel}")(lambda channel: None)),
            (ValueError, lambda: data(summary="ok", stream="a", stream_interval=0)),
            (ValueError, lambda: data(summary="ok", stream="a", stream_interval=True)),
            (ValueError, lambda: tlm_stream(interval=0)),
            (ValueError, lambda: tlm_stream(interval=-1)),
            (ValueError, lambda: tlm_stream(interval=True)),
        ]
        # Stream names become NATS subject tokens: wildcards and dots must not get in.
        cases += [(ValueError, lambda n=n: tlm_stream(interval=1.0, name=n))
                  for n in ("a b", "*", ">", "x.y", "")]
        cases += [(ValueError, lambda: _client().declare_tlm_stream("a.b"))]
        for i, (error, build) in enumerate(cases):
            with self.subTest(case=i), self.assertRaises(error):
                build()


class LifecycleHookTests(unittest.IsolatedAsyncioTestCase):
    def test_misdeclared_hooks_are_refused_naming_the_method(self) -> None:
        def e_stop(self) -> None:
            pass

        class Subclass(UndecoratedHookDriver):
            """The undecorated estop is in a base class written for PUDA."""

        for method, declare in (("e_stop", lambda: hook(e_stop)),
                                ("HookCommandDriver.reset", lambda: _runner(HookCommandDriver())),
                                ("UndecoratedHookDriver.estop", lambda: _runner(UndecoratedHookDriver())),
                                ("UndecoratedHookDriver.estop", lambda: _runner(Subclass()))):
            with self.subTest(method=method), self.assertRaisesRegex(LifecycleHookError, method):
                declare()

    def test_vendor_method_with_a_hook_name_is_ignored(self) -> None:
        with self.assertLogs("puda.command", "WARNING") as logs:
            self.assertEqual(resolve_hook_names(VendorDriver()), {"pause"})
        self.assertIn("VendorDriver.reset", logs.output[0])

    async def test_shutdown_is_never_remotely_callable(self) -> None:
        runner = _runner(HookDriver())
        queued = await runner._handle_execute(message("shutdown"))
        self.assertEqual(queued.code, CommandResponseCode.EXECUTION_ERROR)
        immediate = await runner._handle_immediate(message("shutdown", run_id=""))
        self.assertEqual(immediate.code, CommandResponseCode.UNKNOWN_COMMAND)


class DiscoveryTests(unittest.TestCase):
    def test_machine_state_method_is_used(self) -> None:
        client = _client()
        driver = StatefulDriver()
        EdgeRunner(client, driver)
        driver.homed = False
        self.assertEqual(client.state_handler(), {"homed": False})

        client = _client()
        EdgeRunner(client, StatefulDriver(), state_handler=lambda: {"x": 1})
        self.assertEqual(client.state_handler(), {"x": 1})

        client = _client()
        EdgeRunner(client, HookDriver())
        self.assertIsNone(client.state_handler)

        with self.assertRaises(ValueError):
            _runner(TwoStates())

    def test_description_is_the_first_docstring_paragraph(self) -> None:
        self.assertEqual(machine_description(BioShake()), "Shaker with a heated plate.")
        self.assertIsNone(machine_description(HookDriver()))
        for kwargs, driver, expected in [
            ({}, BioShake(), "Shaker with a heated plate."),
            ({"description": "Explicit override."}, BioShake(), "Explicit override."),
            ({}, HookDriver(), None),
        ]:
            client = _client(**kwargs)
            EdgeRunner(client, driver)
            self.assertEqual(client.description, expected)

    def test_tlm_streams_are_discovered_with_name_override(self) -> None:
        streams = {name: spec for name, _, spec in iter_tlm_stream_methods(StreamDriver())}
        self.assertEqual({n: s.interval for n, s in streams.items()}, {"weight": 0.01, "pos": 3.0})

        class Dup:
            @tlm_stream(interval=1.0, name="w")
            def a(self) -> dict:
                return {}

            @tlm_stream(interval=1.0, name="w")
            def b(self) -> dict:
                return {}

        with self.assertRaises(ValueError):
            iter_tlm_stream_methods(Dup())


if __name__ == "__main__":
    unittest.main()
