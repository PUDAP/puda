"""Command lifecycle for the machine edge: parse, validate, execute, ack, respond."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from nats.aio.msg import Msg
from pydantic import ValidationError

from .models import (
    CommandResponse,
    CommandResponseCode,
    CommandResponseStatus,
    ImmediateCommand,
    MachineState,
    MessageType,
    NATSMessage,
    _get_current_timestamp,
)
from .run_manager import RunManager

if TYPE_CHECKING:
    from .edge_nats_client import EdgeNatsClient

logger = logging.getLogger(__name__)

KEEP_ALIVE_INTERVAL = 25  # seconds
RESULT_MEMORY = 64  # queued results remembered by stream sequence


def _stream_seq(msg: Msg) -> int | None:
    """JetStream stream sequence of a delivered message, if known."""
    try:
        return int(msg.metadata.sequence.stream)
    except Exception:
        return None


def _num_delivered(msg: Msg) -> int:
    """How many times JetStream has delivered this message (1 if unknown)."""
    try:
        return int(msg.metadata.num_delivered)
    except Exception:
        return 1

CommandHandler = Callable[[NATSMessage], Awaitable[CommandResponse]]


def _ok() -> CommandResponse:
    return CommandResponse(status=CommandResponseStatus.SUCCESS)


def _error(code: CommandResponseCode, message: str, data: dict | None = None) -> CommandResponse:
    return CommandResponse(
        status=CommandResponseStatus.ERROR,
        code=code,
        message=message,
        data=data,
    )


class CommandProcessor:
    """Owns run/pause state and the queue + immediate command protocol.

    Transport (JetStream, response subjects, KV state) stays on EdgeNatsClient.
    """

    def __init__(self, client: EdgeNatsClient):
        self._client = client
        self.run_manager = RunManager(machine_id=client.machine_id)
        self._pause_lock = asyncio.Lock()
        # Immediate verbs other than estop run one at a time, in arrival order.
        self._immediate_lock = asyncio.Lock()
        # Results of recent queued commands by stream sequence, so a
        # redelivery is answered again instead of run again.
        self._results: dict[int, tuple[str | None, bool]] = {}
        # Stream sequences this edge NAKed on pause; their redelivery may run.
        self._nacked: set[int] = set()
        self._is_paused = False
        # Set by ESTOP, cleared only by a successful RESET.
        self._is_estopped = False
        # Set while queued commands may start: not paused, or estopped (so held
        # and pulled commands are discarded instead of waiting forever).
        self._runnable = asyncio.Event()
        self._runnable.set()
        # Queued commands that have started, oldest first, until their result is
        # stored. More than one only if all are concurrent and of one run (§8.7).
        self._running: list[dict] = []
        self._settled = asyncio.Event()  # set when a command leaves _running
        self._tasks: set[asyncio.Task] = set()  # the concurrent ones
        self._failed = False  # one of the commands running together failed
        self.concurrent_commands: frozenset[str] = frozenset()  # set by EdgeRunner
        # What the previous edge process left in MACHINE_STATE (§9.2 rows 0b, 0c,
        # 5). None until read: then a redelivery is always outcome unknown.
        self._previous_state: dict | None = None
        self._interrupted: set[str] = set()
        self._restart_runs: set[str] = set()

    def set_previous_state(self, state: dict) -> None:
        """Record the state the previous edge process left behind ({} if none).

        Its ``running`` entries name the queued commands that may have been
        running when it stopped; every other command queued before the restart
        never ran and is skipped. If they cannot be read, nothing is skipped: a
        redelivered command is outcome unknown.
        """
        entries = state.get("running", [])
        readable = isinstance(entries, list) and all(isinstance(e, dict) and e.get("command_id") for e in entries)
        self._previous_state = dict(state) if readable else None
        if not readable:
            entries = []
        self._interrupted = {e["command_id"] for e in entries}
        self._restart_runs = {
            r for r in (state.get("run_id"), *(e.get("run_id") for e in entries)) if isinstance(r, str) and r
        }

    def running_marker(self) -> list[dict] | None:
        """The ``running`` field of MACHINE_STATE: the queued commands that have started.

        Put with every state while a queued command runs, so after a crash the
        next edge process knows which redelivered command may have acted.
        """
        return [
            {key: entry[key] for key in ("name", "params", "step_number", "run_id", "command_id", "started_at")}
            for entry in self._running
        ] or None

    def _executing(self) -> list[dict]:
        """Running commands whose driver call has not returned."""
        return [entry for entry in self._running if not entry["returned"]]

    @property
    def is_busy(self) -> bool:
        return bool(self._executing())

    @property
    def is_estopped(self) -> bool:
        return self._is_estopped

    @property
    def is_paused(self) -> bool:
        return self._is_paused

    def _update_runnable(self) -> None:
        if self._is_paused and not self._is_estopped:
            self._runnable.clear()
        else:
            self._runnable.set()

    async def wait_until_runnable(self) -> None:
        """Block the queue pull loop while paused; pause holds the queue."""
        await self._runnable.wait()

    @asynccontextmanager
    async def _keep_message_alive(self, msg: Msg, interval: int = KEEP_ALIVE_INTERVAL):
        """Reset the JetStream redelivery timer while a handler runs."""
        async def _heartbeat():
            while True:
                await asyncio.sleep(interval)
                try:
                    await msg.in_progress()
                    logger.debug("Reset redelivery timer via keep-alive")
                except Exception as e:
                    # Disconnected: keep trying, the connection may come back.
                    logger.debug("Keep-alive failed (%s); retrying", e)

        task = asyncio.create_task(_heartbeat())
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    def _response_text(self, msg: Msg, response: CommandResponse, *, any_envelope: bool = False) -> str | None:
        """The RESPONSE-typed copy of the command in *msg*, as JSON text.

        Returns None when the payload cannot be opened, or (unless
        *any_envelope*) when a malformed envelope cannot be correlated.
        """
        try:
            plain = self._client.encryption.open_payload(msg.subject, msg.data)
        except Exception as e:
            logger.error("Cannot open command payload; no response sent: %s", e)
            return None
        try:
            original = NATSMessage.model_validate_json(plain)
        except ValidationError:
            text = self._correlatable_response(plain, response)
            if text is None and any_envelope:
                text = json.dumps({"response": response.model_dump(mode="json")})
            if text is None:
                logger.error("Malformed command cannot be correlated; no response sent")
            return text
        header = original.header.model_copy(
            update={"message_type": MessageType.RESPONSE, "timestamp": _get_current_timestamp()}
        )
        return original.model_copy(update={"header": header, "response": response}).model_dump_json()

    async def _publish_command_response(
        self,
        msg: Msg,
        response: CommandResponse,
        subject: str,
    ) -> None:
        """Publish a RESPONSE-typed copy of the original command to JetStream."""
        js = self._client.js
        if not js:
            return
        text = self._response_text(msg, response)
        if text is None:
            return
        try:
            await js.publish(subject=subject, payload=self._client.encryption.seal(subject, text.encode()))
            logger.info("Published command response to JetStream: %s", text)
        except Exception as e:
            logger.error("Error publishing command response: %s", e)

    async def _publish_queue_result(self, msg: Msg, text: str) -> None:
        """Publish a queued command's response and wait until JetStream stores it.

        Called before the message is acked, so a result is never lost: while
        the broker is unreachable this retries, keeping the message alive, until
        it succeeds. Nats-Msg-Id makes a republished result a duplicate that
        JetStream drops.
        """
        subject = self._client.response_queue
        seq = _stream_seq(msg)
        headers = {"Nats-Msg-Id": f"{self._client.machine_id}:{seq}"} if seq is not None else None
        payload = self._client.encryption.seal(subject, text.encode())
        delay = 0.5
        async with self._keep_message_alive(msg):
            while True:
                js = self._client.js  # None while reconnecting
                if js is not None:
                    try:
                        await js.publish(subject=subject, payload=payload, headers=headers)
                        logger.info("Published command response to JetStream: %s", text)
                        return
                    except Exception as e:
                        logger.warning("Response not stored yet (%s); retrying in %.1fs", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 5.0)

    async def _reply_immediate(self, msg: Msg, response: CommandResponse) -> None:
        """Answer an immediate request on its reply inbox, then record a copy.

        The reply is what the client waits for. The copy on the
        RESPONSE_IMMEDIATE stream is history for loggers; it is published
        after the reply so it never delays it.
        """
        text = self._response_text(msg, response, any_envelope=True)
        if text is None:
            return
        # Only a full envelope is recorded; loggers and history need the
        # correlation fields.
        record = '"header"' in text
        if msg.reply:
            try:
                await msg.respond(self._client.encryption.seal(msg.reply, text.encode()))
            except Exception as e:
                logger.error("Error replying to immediate command: %s", e)
        js = self._client.js
        subject = self._client.response_immediate
        if js is not None and record:
            try:
                await js.publish(subject=subject, payload=self._client.encryption.seal(subject, text.encode()))
            except Exception as e:
                logger.warning("Could not record immediate response on %s: %s", subject, e)
        logger.info("Answered immediate command: %s", text)

    @staticmethod
    def _correlatable_response(plain: bytes, response: CommandResponse) -> str | None:
        """Echo an envelope that failed validation, if clients can still match it.

        Clients correlate on (run_id, step_number, machine_id), so a response is
        only useful when the payload is a JSON object whose header and command
        carry those fields with usable types.
        """
        try:
            original = json.loads(plain)
        except ValueError:
            return None
        if not isinstance(original, dict):
            return None
        header, command = original.get("header"), original.get("command")
        if not isinstance(header, dict) or not isinstance(command, dict):
            return None
        if not isinstance(header.get("machine_id"), str):
            return None
        if not (header.get("run_id") is None or isinstance(header.get("run_id"), str)):
            return None
        step = command.get("step_number")
        if not isinstance(step, int) or isinstance(step, bool):
            return None
        header = {**header, "message_type": MessageType.RESPONSE.value,
                  "timestamp": _get_current_timestamp()}
        return json.dumps({**original, "header": header,
                           "response": response.model_dump(mode="json")})

    @staticmethod
    def _invalid_envelope(error: ValidationError) -> CommandResponse:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in item['loc']) or '<root>'}: {item['msg']}"
            for item in error.errors()[:5]
        )
        return _error(CommandResponseCode.EXECUTION_ERROR, f"Invalid command envelope: {problems}")

    @staticmethod
    async def _nak_confirmed(msg: Msg) -> None:
        """NAK and wait for the server to confirm it.

        A plain (fire-and-forget) NAK can reach the server after the next pull,
        which then gets a newer command first. A confirmed NAK puts the message
        back at the head of the redelivery queue before anything else is pulled.
        """
        client = getattr(msg, "_client", None)
        if client is not None and msg.reply:
            try:
                await client.request(msg.reply, b"-NAK", timeout=5)
                return
            except Exception as e:
                logger.warning("Confirmed NAK failed (%s); sending a plain NAK", e)
        await msg.nak()

    async def _respond_queue(
        self,
        msg: Msg,
        response: CommandResponse,
        *,
        ack: bool = False,
        term: bool = False,
        end_run_id: str | None = None,
        end_reason: str = "completed",
    ) -> None:
        """Answer a queued command: store the result first, then ack or term.

        If the edge dies in between, the message is redelivered; the result
        record, or the redelivery rule in process_queue, stops it running again.
        """
        if end_run_id is not None:
            await self.run_manager.end_run(end_run_id, end_reason)
        text = self._response_text(msg, response)
        if text is not None:
            await self._publish_queue_result(msg, text)
        self._remember_result(msg, text, term)
        if term:
            await msg.term()
        elif ack:
            await msg.ack()

    def begin_driver_call(self, command_id: str) -> str | None:
        """Record that the driver is called for this queued command, or return why it must not be.

        The latch counts even when no command was marked: an estop handled
        between the row 2 check and the start of the command marks nothing.
        """
        entry = next((entry for entry in self._running if entry["command_id"] == command_id), None)
        if entry is not None and entry["stopped_by"] is not None:
            return entry["stopped_by"]
        if self._is_estopped:
            return "estop"
        if entry is not None:
            entry["called"] = True
        return None

    async def _publish_state(self, payload: dict[str, Any]) -> None:
        """Put machine state; while the estop latch is set it always reads estopped (§9.6)."""
        if self._is_estopped and payload.get("state") != MachineState.OFFLINE:
            payload = {**payload, "state": MachineState.ESTOPPED}
        await self._client.publish_state(payload)

    def _remember_result(self, msg: Msg, text: str | None, term: bool) -> None:
        seq = _stream_seq(msg)
        if seq is None:
            return
        self._results[seq] = (text, term)
        while len(self._results) > RESULT_MEMORY:
            self._results.pop(next(iter(self._results)))

    async def process_queue(self, msg: Msg, handler: CommandHandler) -> None:
        """Parse -> validate -> handle -> ack/nak/term a queued command.

        Returns once the command is answered, or once it has started if it is
        concurrent, so the next one can be pulled (§8.7).
        """
        seq = _stream_seq(msg)
        if seq is not None and seq in self._results:
            # Redelivered after its result was stored but before the ack took
            # effect: send the same result again (a duplicate JetStream drops)
            # and settle it. It never runs twice.
            text, term = self._results[seq]
            logger.info("Redelivered command (stream seq %s) already answered; not running it again", seq)
            if text is not None:
                await self._publish_queue_result(msg, text)
            await (msg.term() if term else msg.ack())
            return
        try:
            try:
                message = NATSMessage.model_validate_json(
                    self._client.encryption.open_payload(msg.subject, msg.data)
                )
            except ValidationError as e:
                # Malformed: never redeliver, leave the run alone, and answer
                # if the client can still correlate the response.
                logger.error("Malformed queued command (terminating): %s", e)
                await self._respond_queue(msg, self._invalid_envelope(e), term=True)
                return
            run_id = message.header.run_id
            step_number = message.command.step_number if message.command else None
            command = message.command.name if message.command else None
            command_id = (message.header.model_extra or {}).get("command_id")
            if not isinstance(command_id, str) or not command_id:
                logger.error("Queued command %s (step %s) has no command_id (terminating)", command, step_number)
                await self._respond_queue(
                    msg,
                    _error(
                        CommandResponseCode.EXECUTION_ERROR,
                        "Invalid command envelope: header.command_id: required on queued commands",
                    ),
                    term=True,
                )
                return

            if (
                _num_delivered(msg) > 1
                and seq not in self._nacked
                and self._previous_state is not None
                and command_id not in self._interrupted
            ):
                # Row 0c: delivered before but never started (it was NAKed on
                # pause, or delivered to a pull that expired): the previous
                # edge's running marker names another command, or none.
                logger.warning("Redelivered command %s (step %s) never ran; skipping it",
                               command, step_number)
                await self._respond_queue(
                    msg,
                    _error(
                        CommandResponseCode.COMMAND_CANCELLED,
                        "Skipped: delivered before the edge restarted, or in a lost delivery, "
                        "and never started; it was not run",
                    ),
                    term=True,
                )
                return
            if _num_delivered(msg) > 1 and seq not in self._nacked:
                # Delivered before, with no result on record: this edge lost
                # track of it (it restarted while handling it). The hardware
                # may have acted, so it must not run again.
                logger.error("Redelivered command %s (step %s) has no result; not running it again",
                             command, step_number)
                await self._respond_queue(
                    msg,
                    _error(
                        CommandResponseCode.EXECUTION_ERROR,
                        "Redelivered without a result: the edge restarted while handling this "
                        "command. Outcome unknown; it was not run again",
                    ),
                    term=True,
                    end_run_id=run_id if self.run_manager.get_active_run_id() == run_id else None,
                    end_reason=f"step {step_number} ({command}) was redelivered with its outcome unknown",
                )
                return
            concurrent = command in self.concurrent_commands
            async with self._keep_message_alive(msg):
                while not self._may_start(run_id, concurrent):
                    self._settled.clear()
                    await self._settled.wait()
            # From here on nothing else can start; a pause, estop, end or failure
            # during the wait is caught by the checks below.
            if self._is_estopped:
                # Discard, do not redeliver: work queued before an estop must
                # not run after the reset. Checked after row 0b, so a command
                # that may already have run is reported as outcome unknown.
                await self._respond_queue(
                    msg,
                    _error(
                        CommandResponseCode.MACHINE_ESTOPPED,
                        "Machine emergency stopped; send reset before queuing commands",
                    ),
                    term=True,
                )
                return
            self._nacked.discard(seq)
            if self._is_paused:
                # Delivered just as the queue was paused: give it back to the
                # stream unanswered. The pull loop waits for resume, and
                # JetStream redelivers it before newer commands.
                logger.info("Queue paused: returning %s (step %s) to the stream", command, step_number)
                if seq is not None:
                    self._nacked.add(seq)
                await self._nak_confirmed(msg)
                return

            if run_id is None:
                await self._respond_queue(
                    msg,
                    _error(CommandResponseCode.EXECUTION_ERROR, "Command requires run_id"),
                    ack=True,
                )
                return

            if not await self.run_manager.validate_run_id(run_id):
                await self._respond_queue(msg, self._inactive_run_error(run_id), ack=True)
                return

            entry = {"name": command, "params": (message.command.params if message.command else None) or {},
                     "step_number": step_number, "run_id": run_id, "command_id": command_id,
                     "concurrent": concurrent, "started": time.monotonic(), "started_at": _get_current_timestamp(),
                     "called": False, "stopped_by": None, "returned": False}
            self._running.append(entry)
        except Exception as e:
            logger.error("Handler failed (terminating message): %s", e)
            await self._respond_queue(msg, _error(CommandResponseCode.EXECUTION_ERROR, str(e)), term=True)
            return
        if concurrent:
            task = asyncio.create_task(self._run_queued(msg, message, entry, handler))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        else:
            await self._run_queued(msg, message, entry, handler)

    def _may_start(self, run_id: str | None, concurrent: bool) -> bool:
        """Whether a command may start beside the running ones (§8.7)."""
        return not self._running or (
            concurrent and all(entry["concurrent"] and entry["run_id"] == run_id for entry in self._running)
        )

    async def _run_queued(self, msg: Msg, message: NATSMessage, entry: dict, handler: CommandHandler) -> None:
        """Run a started command, store its result, then put the resulting state."""
        run_id = entry["run_id"]
        step = f"step {entry['step_number']} ({entry['name']})"
        try:
            try:
                async with self._keep_message_alive(msg):
                    response = await handler(message)
            except Exception as e:
                logger.error("Handler failed (terminating message): %s", e)
                response = _error(CommandResponseCode.EXECUTION_ERROR, str(e))
            entry["returned"] = True
            if entry["stopped_by"] is not None:
                # Answered only now that the driver call has returned, so the
                # next queued command can never overlap it.
                response = _error(
                    CommandResponseCode.COMMAND_CANCELLED, f"Stopped by {entry['stopped_by']}", response.data
                )
            response.started_at = entry["started_at"] if entry["called"] else None
            failed = response.status == CommandResponseStatus.ERROR
            if failed and entry["stopped_by"] is None:
                self._failed = True
            code = getattr(response.code, "value", response.code)
            try:
                await self._respond_queue(
                    msg, response, ack=not failed, term=failed,
                    end_run_id=run_id if failed and self.run_manager.get_active_run_id() == run_id else None,
                    end_reason=f"{step} failed with {code}",
                )
            except Exception as e:
                # The result is stored; a redelivery is answered with it again.
                logger.warning("Could not ack %s: %s", step, e)
        except asyncio.CancelledError:
            logger.info("Handler execution cancelled: run_id=%s, %s", run_id, step)
            # Edge shutting down: try briefly to store the result, then stop.
            response = _error(CommandResponseCode.COMMAND_CANCELLED, "Command cancelled")
            response.started_at = entry["started_at"] if entry["called"] else None
            try:
                await asyncio.wait_for(
                    self._respond_queue(
                        msg,
                        response,
                        ack=True,
                        end_run_id=run_id if self.run_manager.get_active_run_id() == run_id else None,
                        end_reason=f"the edge shut down during {step}",
                    ),
                    timeout=5,
                )
                self._running.remove(entry)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                # It stays in the state's running list: after the restart this
                # command is outcome unknown, not skipped.
                logger.warning("Shutdown: result of %s not stored", step)
            raise
        self._running.remove(entry)
        self._settled.set()
        if self._running:
            state, active = MachineState.BUSY, self.run_manager.get_active_run_id()
        else:
            state = MachineState.ERROR if self._failed else MachineState.IDLE
            # A failure has ended the run; the state still names it.
            active = self.run_manager.get_active_run_id() or (run_id if self._failed else None)
            self._failed = False
        await self._publish_state({"state": state, "run_id": active})

    async def cancel_running(self) -> None:
        """Stop waiting for the concurrent commands (edge shutdown)."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def process_immediate(self, msg: Msg, handler: CommandHandler) -> None:
        """Answer an immediate request (start, end, pause, resume, reset, estop).

        Immediate commands are core NATS request/reply: nothing is stored, so a
        command sent while the edge is offline never arrives (the client sees
        no responders) and nothing stale can replay. Every request with a reply
        inbox gets exactly one reply, including malformed ones.

        Each request runs in its own task. ``estop`` is handled at once; the
        other verbs take turns in arrival order, so a slow driver hook never
        delays an emergency stop.
        """
        try:
            try:
                message = NATSMessage.model_validate_json(
                    self._client.encryption.open_payload(msg.subject, msg.data)
                )
            except ValidationError as e:
                # Malformed: nothing runs, machine state is unchanged.
                logger.error("Malformed immediate command: %s", e)
                await self._reply_immediate(msg, self._invalid_envelope(e))
                return
            if message.command is None:
                logger.error("Received message with no command")
                await self._reply_immediate(
                    msg, _error(CommandResponseCode.EXECUTION_ERROR, "Invalid command envelope: command: missing")
                )
                return
            command_name = message.command.name.lower()
            if command_name == ImmediateCommand.ESTOP:
                response = await self._dispatch_immediate(command_name, message.header.run_id, message, handler)
            else:
                async with self._immediate_lock:
                    response = await self._dispatch_immediate(command_name, message.header.run_id, message, handler)
            await self._reply_immediate(msg, response)
        except Exception as e:
            logger.error("Error processing immediate command: %s", e)
            await self._reply_immediate(msg, _error(CommandResponseCode.EXECUTION_ERROR, str(e)))
            await self._publish_state({"state": MachineState.ERROR, "run_id": None})

    async def _dispatch_immediate(
        self,
        command_name: str,
        run_id: str | None,
        message: NATSMessage,
        handler: CommandHandler,
    ) -> CommandResponse:
        match command_name:
            case ImmediateCommand.START:
                return await self._immediate_start(run_id)
            case ImmediateCommand.END:
                return await self._immediate_end(run_id, message, handler)
            case ImmediateCommand.PAUSE:
                return await self._immediate_pause(message, handler)
            case ImmediateCommand.RESUME:
                return await self._immediate_resume(handler, message)
            case ImmediateCommand.RESET:
                return await self._immediate_reset(handler, message)
            case ImmediateCommand.ESTOP:
                return await self._immediate_estop(handler, message)
            case _:
                return _error(
                    CommandResponseCode.UNKNOWN_COMMAND,
                    f"Unknown immediate command: {command_name}",
                )

    def _inactive_run_error(self, run_id: str) -> CommandResponse:
        """Rows 5 and 6: the command's run is not the active run, so it is not run."""
        if run_id in self._restart_runs and self.run_manager.ended_reason(run_id) is None:
            return _error(
                CommandResponseCode.COMMAND_CANCELLED,
                f"Skipped: run {run_id} was active when the edge restarted; this command was not run. "
                "Send start to begin a new run",
            )
        reason = self.run_manager.ended_reason(run_id)
        if reason is not None:
            return _error(
                CommandResponseCode.RUN_ID_MISMATCH,
                f"Run {run_id} ended: {reason}. This command was not run; send start to begin a new run",
            )
        active = self.run_manager.get_active_run_id()
        if active is None:
            return _error(
                CommandResponseCode.RUN_ID_MISMATCH,
                f"No active run: run {run_id} was never started on this edge, or the edge restarted "
                "since. This command was not run; send start first",
            )
        return _error(
            CommandResponseCode.RUN_ID_MISMATCH,
            f"Run ID mismatch: run {active} is active, got {run_id}. This command was not run",
        )

    def _estopped_error(self, command: str) -> CommandResponse:
        return _error(
            CommandResponseCode.MACHINE_ESTOPPED,
            f"Machine emergency stopped; send reset before {command}",
        )

    async def _immediate_start(self, run_id: str | None) -> CommandResponse:
        if self._is_estopped:
            return self._estopped_error("start")
        if not run_id:
            return _error(CommandResponseCode.MISSING_RUN_ID, "START command requires RUN_ID")
        if self.run_manager.get_active_run_id() == run_id:
            # Retrying a start whose reply was lost is safe.
            return CommandResponse(status=CommandResponseStatus.SUCCESS, data={"already_started": True})
        if not await self.run_manager.start_run(run_id):
            return _error(
                CommandResponseCode.RUN_ID_MISMATCH,
                f"cannot start, {self.run_manager.get_active_run_id()} is currently running",
            )
        await self._publish_state({"state": MachineState.IDLE, "run_id": run_id})
        return _ok()

    @staticmethod
    def _describe_running(entries: list[dict]) -> list[dict]:
        return [
            {
                **{key: entry[key] for key in ("name", "params", "step_number", "command_id")},
                "elapsed_s": round(time.monotonic() - entry["started"], 1),
            }
            for entry in entries
        ]

    async def _queued_count(self) -> int | None:
        """Queued commands waiting behind the running ones (None if unknown)."""
        counter = getattr(self._client, "pending_queue_count", None)
        if counter is None:
            return None
        try:
            count = await counter()
        except Exception:
            return None
        return max(0, count - len(self._running))

    async def _immediate_end(
        self, run_id: str | None, message: NATSMessage, handler: CommandHandler
    ) -> CommandResponse:
        """End the run. Refused while one of its commands runs unless params.abort.

        With ``abort`` the run ends at once: its running commands are marked
        stopped, *handler* starts the driver ``abort`` without waiting for it, and
        each is answered ``COMMAND_CANCELLED`` when its driver call returns.
        Repeating END for a run that already ended succeeds with
        ``already_ended``; with ``abort`` it still stops commands that a failure
        of another one left running (§9.1).
        """
        if not run_id:
            return _error(CommandResponseCode.MISSING_RUN_ID, "END command requires RUN_ID")
        params = (message.command.params if message.command else None) or {}
        abort = params.get("abort") is True
        running = [entry for entry in self._executing() if entry["run_id"] == run_id]
        ended = self.run_manager.get_active_run_id() != run_id
        if ended and not self.run_manager.was_ended(run_id):
            return _error(CommandResponseCode.RUN_ID_MISMATCH, f"Run {run_id} not active")
        if ended and not (abort and running):
            return CommandResponse(status=CommandResponseStatus.SUCCESS, data={"already_ended": True})
        if running and not abort:
            names = ", ".join(f"{entry['name']} (step {entry['step_number']})" for entry in running)
            return _error(
                CommandResponseCode.EXECUTION_LOCKED,
                f"Still running: {names}; wait for it to finish, or end with abort to stop it",
                {"running": self._describe_running(running), "queued": await self._queued_count()},
            )

        data: dict | None = None
        if abort:
            data = {"aborted": [], "driver_abort": False, "queued": await self._queued_count()}
            if ended:
                data["already_ended"] = True
            if running:
                for entry in running:
                    entry["stopped_by"] = "end --abort"
                self._failed = False
                data["aborted"] = self._describe_running(running)
                stop = await handler(message)
                data["driver_abort"] = bool((stop.data or {}).get("driver_abort"))

        # An estop handled meanwhile may already have ended the run.
        if self.run_manager.get_active_run_id() == run_id:
            await self.run_manager.end_run(run_id, "aborted by end --abort" if abort else "completed")
        # busy until an aborted driver call actually returns
        state = MachineState.BUSY if self.is_busy else MachineState.IDLE
        await self._publish_state({"state": state, "run_id": self.run_manager.get_active_run_id()})
        return CommandResponse(status=CommandResponseStatus.SUCCESS, data=data)

    async def _immediate_pause(self, message: NATSMessage, handler: CommandHandler) -> CommandResponse:
        async with self._pause_lock:
            if not self._is_paused:
                self._is_paused = True
                self._update_runnable()
                logger.info("Queue paused")
                await self._publish_state(
                    {"state": MachineState.PAUSED, "run_id": self.run_manager.get_active_run_id()}
                )
        return await handler(message)

    async def _immediate_resume(self, handler: CommandHandler, message: NATSMessage) -> CommandResponse:
        if self._is_estopped:
            return self._estopped_error("resume")
        async with self._pause_lock:
            if self._is_paused:
                self._is_paused = False
                self._update_runnable()
                logger.info("Queue resumed")
                state = MachineState.BUSY if self.is_busy else MachineState.IDLE
                await self._publish_state(
                    {"state": state, "run_id": self.run_manager.get_active_run_id()}
                )
        return await handler(message)

    async def _immediate_reset(self, handler: CommandHandler, message: NATSMessage) -> CommandResponse:
        await self.run_manager.clear_run()
        logger.info("Resetting machine")
        response = await handler(message)
        if (
            response.status == CommandResponseStatus.ERROR
            and response.code == CommandResponseCode.UNKNOWN_COMMAND
        ):
            logger.info("Driver has no reset command; run_id cleared")
            response = _ok()
        if response.status == CommandResponseStatus.SUCCESS:
            if self._is_estopped:
                self._is_estopped = False
                self._update_runnable()
                logger.warning("Emergency stop cleared by reset")
            await self._publish_state({"state": MachineState.IDLE, "run_id": None})
            logger.info("Machine reset")
        else:
            await self._publish_state({"state": MachineState.ERROR, "run_id": None})
            logger.error("Machine reset failed: %s", response.message)
        return response

    async def _immediate_estop(self, handler: CommandHandler, message: NATSMessage) -> CommandResponse:
        """Latch the emergency stop, run the driver estop, and end the active run.

        The latch is set before the driver is called so no queued command can start
        in between. It stays set even if the driver estop fails or is missing, and
        is cleared only by a successful RESET.
        """
        self._is_estopped = True
        self._update_runnable()
        for entry in self._executing():
            entry["stopped_by"] = "estop"
        logger.critical("EMERGENCY STOP received (run_id: %s)", message.header.run_id)
        try:
            response = await handler(message)
        finally:
            await self.run_manager.clear_run("cleared by estop")
            await self._publish_state({"state": MachineState.ESTOPPED, "run_id": None})
        if response.status == CommandResponseStatus.SUCCESS:
            logger.critical("Emergency stop handled: %s", response.message or "driver stop completed")
        else:
            logger.critical("Emergency stop driver call failed: %s", response.message)
        return response
