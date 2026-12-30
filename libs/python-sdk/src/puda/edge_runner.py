"""
Shared edge client logic for machine NATS edge services.

Provides the EdgeRunner class that encapsulates connect-with-retry, command
validation, handler execution, and the main loop so each machine's edge
main.py stays minimal.
"""
from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Awaitable

from .command import (
    LIFECYCLE_HOOKS,
    SDK_UPDATE_ERROR,
    build_command_catalog,
    get_data,
    require_command_names,
    resolve_hook_names,
)
from .edge_nats_client import EdgeNatsClient
from .edge_updater import EdgeUpdater
from .execution_state import ExecutionState
from .models import (
    CommandResponse,
    CommandResponseStatus,
    CommandResponseCode,
    ImmediateCommand,
    MachineState,
    NATSMessage,
)
from .host_health import read_host_health
from .machine_state import find_machine_state_handler
from .tlm_stream import RowJoiner, _command_publisher, iter_tlm_stream_methods, tlm_stream_description

logger = logging.getLogger(__name__)

# Immediate verbs the edge applies itself; the driver hook is optional.
OPTIONAL_LIFECYCLE_HOOKS = frozenset(
    {ImmediateCommand.PAUSE.value, ImmediateCommand.RESUME.value, ImmediateCommand.RESET.value}
)

_HOOK_QUEUE_ERRORS = {
    **{
        verb: f"{verb} is an immediate command; use puda machine {verb} <machine_id>"
        for verb in ("pause", "resume", "reset", "estop")
    },
    "abort": "abort is a lifecycle hook; use puda machine end <machine_id> --run-id <run_id> --abort",
    "shutdown": "shutdown is a lifecycle hook and is not remotely callable",
}

# Seconds end --abort waits for the running command after driver abort.

TLM_STREAM_ERROR_LOG_INTERVAL = 30.0  # seconds
HOST_HEALTH_INTERVAL = 5.0  # seconds


def machine_description(driver: Any) -> str | None:
    """Return the advertised summary from the driver class docstring.

    The first paragraph is collapsed to a single line. That is what
    ``puda machine list`` and ``puda machine info`` show; put a one-sentence
    brief there, with extra detail after a blank line if needed.
    """
    doc = inspect.getdoc(type(driver))
    if not doc:
        return None
    first_paragraph, _, _ = doc.strip().partition("\n\n")
    collapsed = " ".join(first_paragraph.split())
    return collapsed or None


def _normalize_handler_result(result: Any) -> dict | None:
    """
    Convert handler result to a dictionary suitable for JSON serialization.

    Handlers sometimes return enums or other non-dict types, so we normalize
    everything to a dict for JSON. Supports dict, Pydantic model (model_dump),
    objects with to_dict(), or __dict__.
    """
    if result is None:
        return None
    if isinstance(result, dict):
        return result
    if hasattr(result, "model_dump"):
        return result.model_dump()
    if hasattr(result, "to_dict") and callable(result.to_dict):
        return result.to_dict()
    if hasattr(result, "__dict__"):
        return result.__dict__
    return {"result": result}


def _unknown_command(command_name: str) -> CommandResponse:
    logger.error("Unknown or restricted command: %s", command_name)
    return CommandResponse(
        status=CommandResponseStatus.ERROR,
        code=CommandResponseCode.UNKNOWN_COMMAND,
        message=f"Unknown or restricted command: {command_name}",
    )


def _sdk_update_required() -> CommandResponse:
    logger.error(SDK_UPDATE_ERROR)
    return CommandResponse(
        status=CommandResponseStatus.ERROR,
        code=CommandResponseCode.UNKNOWN_COMMAND,
        message=SDK_UPDATE_ERROR,
    )


def _validate_handler(
    driver: Any,
    command_name: str,
    allowed_commands: frozenset[str],
) -> tuple[Any, CommandResponse | None]:
    """
    Validate that a command is decorated with ``@command`` and callable on the driver.

    Returns (handler, error_response). handler is callable or None; error_response is None if valid.
    """
    if not allowed_commands:
        return None, _sdk_update_required()
    if command_name.startswith("_") or command_name not in allowed_commands:
        return None, _unknown_command(command_name)
    handler = getattr(driver, command_name, None)
    if not callable(handler):
        return None, _unknown_command(command_name)
    return handler, None


class _StoppedBeforeStart(Exception):
    """An estop or abort arrived before the driver call was handed to its thread."""


async def _execute_handler(
    handler: Callable[..., Any],
    params: dict | None,
    kwargs: dict | None = None,
    stop_reason: Callable[[], str | None] | None = None,
    publish: Callable[[str, dict[str, Any]], Any] | None = None,
) -> Any:
    """
    Run a synchronous handler in a thread pool so the async wrapper can be cancelled.

    Spreads params as keyword arguments. If kwargs is provided, those are merged
    in (kwargs take precedence on key conflicts). *stop_reason* is checked in the
    same event-loop step that submits the call, so no estop or abort handled
    before the submit can be missed (spec §9.6 step 1). *publish* is what
    ``publish_stream`` calls inside the handler.
    """
    params = params if isinstance(params, dict) else {}
    if kwargs:
        params = {**params, **kwargs}
    if stop_reason is not None and (reason := stop_reason()) is not None:
        raise _StoppedBeforeStart(reason)
    loop = asyncio.get_event_loop()
    context = contextvars.copy_context()
    context.run(_command_publisher.set, publish)
    return await loop.run_in_executor(None, lambda: context.run(handler, **params))


class EdgeRunner:
    """
    Encapsulates the edge service lifecycle: NATS connection, command
    subscription, handler dispatch, and the telemetry main loop.
    """

    def __init__(
        self,
        nats_client: EdgeNatsClient,
        machine_driver: Any,
        telemetry_handler: Callable[[], Awaitable[None]] | None = None,
        state_handler: Callable[[], dict] | None = None,
        host_health: bool = True,
    ) -> None:
        """
        Args:
            nats_client: NATS client used to subscribe to commands and publish
                state, logs, and telemetry.
            machine_driver: Driver instance exposing command handlers. Only
                methods marked with ``@command`` are advertised and executed.
                Handlers must raise to indicate failure; a ``False`` return is
                still a successful response (``{"result": false}``). The class
                docstring's first paragraph is advertised as the machine
                description on ping unless ``nats_client`` already has one.
                Methods marked with ``@tlm_stream`` are polled at their own
                interval and published as telemetry streams.
                A ``@machine_state`` method supplies extra MACHINE_STATE fields.
                A ``@command`` method named ``estop`` is the emergency stop:
                it runs on its own thread for the ``estop`` immediate command,
                even while a queued command is executing.
            telemetry_handler: Optional async callable run every second for
                custom telemetry; no arguments. The runner publishes the
                heartbeat and host health itself. Prefer ``@tlm_stream`` on
                the driver.
            state_handler: Optional callable returning a dict to merge into
                the state payload. Overrides the driver's ``@machine_state``
                method; if neither exists, only state/run_id are published.
            host_health: Publish host CPU, memory, and temperature on
                ``tlm.health`` every HOST_HEALTH_INTERVAL seconds. Set False
                if the edge publishes its own health.
        """
        self.nats_client = nats_client
        self.machine_driver = machine_driver
        self.telemetry_handler = telemetry_handler
        self.host_health = host_health
        self._last_host_health_at: float | None = None
        if state_handler is None:
            state_handler = find_machine_state_handler(machine_driver)
        self.state_handler = state_handler
        self.nats_client.set_state_handler(state_handler)
        self.allowed_commands = require_command_names(machine_driver)
        self.hooks = resolve_hook_names(machine_driver)
        if not self.nats_client.description:
            extracted = machine_description(machine_driver)
            if extracted:
                self.nats_client.set_description(extracted)
        logger.info(
            "Remote commands for %s: %s",
            type(machine_driver).__name__,
            ", ".join(sorted(self.allowed_commands)) or "(none)",
        )
        logger.info(
            "Lifecycle hooks for %s: %s",
            type(machine_driver).__name__,
            ", ".join(sorted(self.hooks)) or "(none)",
        )
        self.tlm_streams = iter_tlm_stream_methods(machine_driver)
        for stream_name, func, spec in self.tlm_streams:
            self.nats_client.declare_tlm_stream(
                stream_name, spec.interval, tlm_stream_description(func)
            )
        if self.tlm_streams:
            logger.info(
                "Telemetry streams for %s: %s",
                type(machine_driver).__name__,
                ", ".join(f"{name} ({spec.interval}s)" for name, _, spec in self.tlm_streams),
            )
        self._tlm_stream_tasks: list[asyncio.Task] = []
        # Manage command execution state
        self.exec_state = ExecutionState()
        # Dedicated threads so an emergency stop never waits behind queued
        # commands or telemetry in the default executor.
        self._awaiting_reconnect = False
        # Separate pools: a hung abort hook must never occupy estop's thread.
        self._estop_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="puda-estop")
        self._abort_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="puda-abort")
        self.nats_client.set_runtime_status_handler(self.exec_state.get_runtime_status)
        # Self-update service; release driver resources before process exit
        self.updater = EdgeUpdater(
            nats_client=nats_client,
            shutdown_callback=self._driver_shutdown,
        )

    # -- public API ----------------------------------------------------------

    async def connect(self) -> None:
        """Connect to NATS with infinite retry every 5 seconds."""
        while True:
            if await self.nats_client.connect():
                logger.info("Connected to NATS servers successfully")
                return
            logger.error("Failed to connect to NATS, retrying in 5 seconds...")
            await asyncio.sleep(5)

    async def run(self) -> None:
        """Subscribe to commands and run the main loop."""
        self.nats_client.set_keyring_listener(self._republish_after_keyring)
        # Before consuming commands or overwriting it: which queued command, if
        # any, the previous edge process had started (§9.2 rows 0b, 0c, 5).
        # Unreadable keeps row 0b cautious.
        read_previous = getattr(self.nats_client, "read_previous_state", None)
        commands = getattr(self.nats_client, "commands", None)
        previous = await read_previous() if read_previous is not None else None
        if previous is not None and commands is not None:
            commands.set_previous_state(previous)
        await self._setup_subscriptions()
        # publish commands to KV store (only need to do this once on startup)
        await self._publish_commands()
        # publish initial state so CLI state lookups work before the first command
        await self._publish_state(MachineState.IDLE, self._active_run_id())
        self._start_tlm_streams()
        # Last, so a pong means the edge is ready for commands.
        await self.nats_client.subscribe_ping()
        try:
            await self._run_main_loop()
        finally:
            await self._shutdown()

    async def _shutdown(self) -> None:
        """Publish offline state, release driver resources, and close NATS."""
        logger.info("Shutting down edge runner...")
        await self._stop_tlm_streams()
        try:
            # The active run, so after a restart its queued commands are skipped.
            await self._publish_state(MachineState.OFFLINE, self._active_run_id())
        except Exception as e:
            logger.warning("Failed to publish offline state: %s", e)
        await self._driver_shutdown()
        self._estop_executor.shutdown(wait=False)
        self._abort_executor.shutdown(wait=False)
        try:
            await self.nats_client.disconnect()
        except Exception as e:
            logger.warning("Error closing NATS connection: %s", e)
        logger.info("Edge runner shutdown complete")

    # -- subscription / connection -------------------------------------------

    async def _setup_subscriptions(self) -> None:
        # Immediate first: a backlog of stale immediates is discarded before the
        # queue starts pulling, so queued work never races a replayed start.
        await self.nats_client.subscribe_immediate(self._handle_immediate)
        await self.nats_client.subscribe_queue(self._handle_execute)
        await self.updater.subscribe()
    
    async def _driver_shutdown(self) -> None:
        """
        Best-effort cleanup on the machine driver before the edge exits.
        Calls `shutdown` on the driver (if defined) so serial ports, sockets,
        cameras, etc. are released for the next process.
        """
        method = getattr(self.machine_driver, "shutdown", None)
        if not callable(method):
            logger.info("Driver has no shutdown method; skipping")
            return
        try:
            logger.info("Invoking driver.shutdown() before restart")
            result = method()
            if inspect.isawaitable(result):
                await result
        except Exception as e:
            logger.error("Driver shutdown() raised during shutdown: %s", e, exc_info=True)

    async def _ensure_connection(self) -> bool:
        if self.updater.is_restarting:
            # Update in progress; don't fight the teardown by reconnecting.
            await asyncio.sleep(0.5)
            return False
        nc = self.nats_client.nc
        if nc is not None and not nc.is_closed:
            if self.nats_client.js is None:
                # The client is reconnecting by itself; a second connect() here
                # would leave two live connections (double pongs, double subs).
                self._awaiting_reconnect = True
                await asyncio.sleep(0.5)
                return False
            if self._awaiting_reconnect:
                # The reconnected callback restored JetStream and consumers; put
                # the catalog and state again as on startup.
                self._awaiting_reconnect = False
                await self._publish_commands()
                await self._publish_state(MachineState.IDLE, self._active_run_id())
            return True
        logger.warning("Connection closed, attempting to reconnect...")
        if await self.nats_client.connect():
            await self._setup_subscriptions()
            logger.info("Reconnected and re-subscribed")
            await self._publish_commands()
            await self._publish_state(MachineState.IDLE, self._active_run_id())
            await self.nats_client.subscribe_ping()
            return True
        logger.error("Reconnection failed, retrying in 5 seconds...")
        await asyncio.sleep(5)
        return False

    # -- command handlers ----------------------------------------------------

    async def _handle_execute(self, message: NATSMessage) -> CommandResponse:
        if message.command is None:
            logger.error("Received message with no command")
            return CommandResponse(
                status=CommandResponseStatus.ERROR,
                code=CommandResponseCode.EXECUTION_ERROR,
                message="No command in message",
            )

        run_id = message.header.run_id
        command_name = message.command.name
        params = message.command.params or {}
        kwargs = message.command.kwargs

        if command_name.lower() in LIFECYCLE_HOOKS:
            # Hooks run as part of an immediate action, never as queued work
            # (a queued estop would wait behind the running command).
            return CommandResponse(
                status=CommandResponseStatus.ERROR,
                code=CommandResponseCode.EXECUTION_ERROR,
                message=_HOOK_QUEUE_ERRORS[command_name.lower()],
            )

        logger.info("Queue command received: run_id=%s, command_name=%s, params=%s, kwargs=%s", run_id, command_name, params, kwargs)

        if not await self.exec_state.acquire_lock(run_id):
            logger.warning(
                "Cannot execute %s (run_id: %s): another command is running or cancelled",
                command_name,
                run_id,
            )
            await self._publish_state(MachineState.ERROR)
            await self.nats_client.publish_log(
                "ERROR", f"Cannot execute {command_name}: another command is running"
            )
            return CommandResponse(
                status=CommandResponseStatus.ERROR,
                code=CommandResponseCode.EXECUTION_LOCKED,
                message=f"Cannot execute {command_name}: another command is running or cancelled",
            )

        try:
            await self._publish_state(MachineState.BUSY, run_id)

            handler, error_response = _validate_handler(
                self.machine_driver, command_name, self.allowed_commands
            )
            if error_response is not None:
                await self._publish_state(MachineState.ERROR, run_id)
                return error_response

            task = asyncio.create_task(self._execute_publishing(
                message, handler, params, kwargs, self._queued_stop_reason
            ))
            self.exec_state.set_current_task(task)

            try:
                handler_result = await task
            except _StoppedBeforeStart as stopped:
                logger.warning("%s not started: stopped by %s", command_name, stopped)
                await self._publish_state(MachineState.IDLE, self._active_run_id())
                return CommandResponse(
                    status=CommandResponseStatus.ERROR,
                    code=CommandResponseCode.COMMAND_CANCELLED,
                    message=f"Stopped by {stopped}",
                )
            except asyncio.CancelledError:
                logger.info("Handler execution cancelled (run_id: %s)", run_id)
                return CommandResponse(
                    status=CommandResponseStatus.ERROR,
                    code=CommandResponseCode.COMMAND_CANCELLED,
                    message="Command was cancelled",
                )

            # The active run, not the message's: an abort may have ended it.
            await self._publish_state(MachineState.IDLE, self._active_run_id())
            await self.nats_client.publish_log("INFO", f"Command {command_name} completed")
            return CommandResponse(
                status=CommandResponseStatus.SUCCESS,
                data=_normalize_handler_result(handler_result),
            )
        except Exception as e:
            logger.error("Execute handler error (recoverable): %s", e, exc_info=True)
            await self._publish_state(MachineState.ERROR, run_id)
            return CommandResponse(
                status=CommandResponseStatus.ERROR,
                code=CommandResponseCode.EXECUTION_ERROR,
                message=str(e),
            )
        finally:
            self.exec_state.release_lock()

    async def _handle_immediate(self, message: NATSMessage) -> CommandResponse:
        if message.command is None:
            logger.error("Received immediate message with no command")
            return CommandResponse(
                status=CommandResponseStatus.ERROR,
                code=CommandResponseCode.EXECUTION_ERROR,
                message="No command in message",
            )

        command_name = message.command.name
        params = message.command.params or {}
        kwargs = message.command.kwargs
        run_id = message.header.run_id

        if command_name.lower() == ImmediateCommand.ESTOP:
            return await self._handle_estop(message)
        if command_name.lower() == ImmediateCommand.END:
            return await self._handle_abort()

        try:
            logger.info("Executing immediate command: %s (run_id: %s)", command_name, run_id)
            verb = command_name.lower()
            if verb in OPTIONAL_LIFECYCLE_HOOKS:
                return await self._call_lifecycle_hook(verb, params, kwargs)
            handler, error_response = _validate_handler(
                self.machine_driver, command_name, self.allowed_commands
            )
            if error_response is not None:
                return error_response
            handler_result = await self._execute_publishing(message, handler, params, kwargs)
            logger.info("Immediate command %s completed (run_id: %s)", command_name, run_id)
            return CommandResponse(
                status=CommandResponseStatus.SUCCESS,
                data=_normalize_handler_result(handler_result),
            )
        except Exception as e:
            logger.error("Immediate command handler error: %s", e, exc_info=True)
            return CommandResponse(
                status=CommandResponseStatus.ERROR,
                code=CommandResponseCode.EXECUTION_ERROR,
                message=str(e),
            )

    async def _call_lifecycle_hook(self, verb: str, params: dict, kwargs: dict | None) -> CommandResponse:
        """Run the driver's pause/resume/reset hook, or succeed if it has none.

        The edge has already applied pause, resume or reset itself; the hook
        only adds machine-specific behaviour, so its absence is not an error.
        """
        if verb not in self.hooks:
            logger.info("Driver has no %s hook; edge-side %s applied", verb, verb)
            return CommandResponse(status=CommandResponseStatus.SUCCESS)
        result = await _execute_handler(getattr(self.machine_driver, verb), params, kwargs)
        logger.info("Driver %s hook completed", verb)
        return CommandResponse(
            status=CommandResponseStatus.SUCCESS, data=_normalize_handler_result(result)
        )

    async def _handle_abort(self) -> CommandResponse:
        """Start the driver ``abort`` hook for ``end --abort`` and return.

        Nothing waits for the running command: it keeps its driver thread and is
        answered ``COMMAND_CANCELLED`` when that call returns, and the queue does
        not move on before then. The hook runs on its own thread; an error it
        raises later is logged and published as an ``evt.log`` ERROR.
        """
        data: dict = {"driver_abort": False}
        if "abort" in self.hooks:
            loop = asyncio.get_running_loop()
            future = loop.run_in_executor(self._abort_executor, getattr(self.machine_driver, "abort"))
            future.add_done_callback(self._report_abort_failure)
            data["driver_abort"] = True
        await self.nats_client.publish_log("WARNING", "Run aborted by end --abort")
        return CommandResponse(status=CommandResponseStatus.SUCCESS, data=data)

    def _report_abort_failure(self, future: asyncio.Future) -> None:
        if future.cancelled() or future.exception() is None:
            return
        error = future.exception()
        logger.error("Driver abort raised: %s", error, exc_info=error)
        asyncio.ensure_future(self.nats_client.publish_log("ERROR", f"Driver abort failed: {error}"))

    async def _handle_estop(self, message: NATSMessage) -> CommandResponse:
        """Run the driver ``estop`` and cancel the running queued command.

        The driver call starts first, on a dedicated thread, so the hardware stop
        is not delayed. Cancelling the queued command only stops waiting for it;
        its worker thread returns once the hardware call does.
        """
        command = message.command
        params = (command.params if command else None) or {}
        kwargs = command.kwargs if command else None
        stop: asyncio.Future | None = None
        if ImmediateCommand.ESTOP.value in self.hooks:
            handler = getattr(self.machine_driver, ImmediateCommand.ESTOP.value)
            merged = {**params, **(kwargs or {})}
            stop = asyncio.get_running_loop().run_in_executor(
                self._estop_executor, lambda: handler(**merged)
            )
        # The running queued command is not cancelled: it is answered
        # COMMAND_CANCELLED when its driver call returns (the estop should make
        # it return), so nothing can overlap it.
        await self.nats_client.publish_log("CRITICAL", "Emergency stop received")
        if stop is None:
            return CommandResponse(
                status=CommandResponseStatus.SUCCESS,
                message="Queue halted; the driver has no estop hook, so no hardware stop was sent",
                data={"hardware_stop": False},
            )
        try:
            result = await stop
        except Exception as e:
            logger.critical("Driver estop raised: %s", e, exc_info=True)
            return CommandResponse(
                status=CommandResponseStatus.ERROR,
                code=CommandResponseCode.EXECUTION_ERROR,
                message=f"Driver estop failed: {e}",
            )
        return CommandResponse(
            status=CommandResponseStatus.SUCCESS,
            data=_normalize_handler_result(result),
        )

    # -- helpers -------------------------------------------------------------

    def _queued_stop_reason(self) -> str | None:
        """Why the queued command must not start now, or None."""
        commands = getattr(self.nats_client, "commands", None)
        return commands.queued_stop_reason() if commands is not None else None

    async def _execute_publishing(
        self,
        message: NATSMessage,
        handler: Callable[..., Any],
        params: dict | None,
        kwargs: dict | None,
        stop_reason: Callable[[], str | None] | None = None,
    ) -> Any:
        """Run *handler*; what it gives ``publish_stream`` is all sent before this returns."""
        source = {
            "run_id": message.header.run_id,
            "command_id": (message.header.model_extra or {}).get("command_id"),
            "command": message.command.name,
        }
        described = get_data(handler)
        rows = RowJoiner(self.nats_client.publish_tlm_stream, described.stream_interval if described else 1.0)
        loop = asyncio.get_running_loop()

        def publish(name: str, data: dict[str, Any]) -> None:
            loop.call_soon_threadsafe(rows.add, name, {**data, **source})

        try:
            return await _execute_handler(handler, params, kwargs, stop_reason, publish)
        finally:
            await asyncio.sleep(0)  # the last publish() calls may still be queued on the loop
            await rows.close()

    def _active_run_id(self) -> str | None:
        commands = getattr(self.nats_client, "commands", None)
        return commands.run_manager.get_active_run_id() if commands is not None else None

    async def _publish_state(self, state: MachineState, run_id: str | None = None) -> None:
        # only default values here. EdgeNatsClient.publish_state() adds the registered state_handler fields.
        commands = getattr(self.nats_client, "commands", None)
        if state != MachineState.OFFLINE and getattr(commands, "is_estopped", False):
            # Keep the latched estop visible across reconnects and command results.
            state = MachineState.ESTOPPED
        payload: dict[str, Any] = {"state": state, "run_id": run_id}
        await self.nats_client.publish_state(payload)

    async def _republish_after_keyring(self) -> None:
        await self.nats_client.republish_state()
        
    async def _publish_commands(self) -> None:
        text, catalog = build_command_catalog(self.machine_driver)
        payload: dict[str, Any] = {"commands": text, "catalog": catalog, "hooks": sorted(self.hooks)}
        await self.nats_client.publish_commands(payload)

    async def _publish_host_health(self) -> None:
        if not self.host_health:
            return
        now = time.monotonic()
        if self._last_host_health_at is not None and now - self._last_host_health_at < HOST_HEALTH_INTERVAL:
            return
        self._last_host_health_at = now
        vitals = await asyncio.get_running_loop().run_in_executor(None, read_host_health)
        await self.nats_client.publish_health(vitals)

    def _start_tlm_streams(self) -> None:
        for stream_name, func, spec in self.tlm_streams:
            method = func.__get__(self.machine_driver, type(self.machine_driver))
            self._tlm_stream_tasks.append(
                asyncio.create_task(self._poll_tlm_stream(stream_name, method, spec.interval))
            )

    async def _stop_tlm_streams(self) -> None:
        tasks, self._tlm_stream_tasks = self._tlm_stream_tasks, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _poll_tlm_stream(
        self, stream_name: str, method: Callable[[], Any], interval: float
    ) -> None:
        """Sample *method* every *interval* seconds and publish non-None results."""
        loop = asyncio.get_running_loop()
        next_at = time.monotonic()
        last_error_log: float | None = None
        while True:
            try:
                if self.nats_client.nc is not None:
                    data = await loop.run_in_executor(None, method)
                    if data is not None:
                        await self.nats_client.publish_tlm_stream(
                            stream_name, _normalize_handler_result(data)
                        )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                now = time.monotonic()
                if last_error_log is None or now - last_error_log >= TLM_STREAM_ERROR_LOG_INTERVAL:
                    last_error_log = now
                    logger.error("Error sampling tlm stream %s: %s", stream_name, e, exc_info=True)
            next_at += interval
            now = time.monotonic()
            if next_at < now:
                next_at = now
            await asyncio.sleep(next_at - now)

    async def _run_main_loop(self) -> None:
        """Never returns; every second runs ensure_connection, heartbeat, host health, and telemetry_handler."""
        while True:
            try:
                if not await self._ensure_connection():
                    continue
                try:
                    await self.nats_client.publish_heartbeat()
                    await self._publish_host_health()
                    if self.telemetry_handler is not None:
                        await self.telemetry_handler()
                    await asyncio.sleep(1)
                except Exception as e:
                    logger.error("Error publishing telemetry: %s", e, exc_info=True)
                    await asyncio.sleep(1)
            except asyncio.CancelledError:
                logger.info("Main loop cancelled, shutting down...")
                raise
            except Exception as e:
                logger.error("Unexpected error in main loop: %s", e, exc_info=True)
                await asyncio.sleep(5)
