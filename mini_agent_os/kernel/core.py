import asyncio
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable

from mini_agent_os.config import KernelConfig
from mini_agent_os.kernel.acb import ACB, InvalidStateTransitionError, ProcessStatus as S, SyscallRequest
from mini_agent_os.kernel.memory import MemoryManager
from mini_agent_os.kernel.ports import BaseLLMDriver, BaseSummarizer, Event, LLMResponse, StoragePort
from mini_agent_os.kernel.scheduler import Scheduler, quota_error
from mini_agent_os.kernel.syscall import CallContext, PreparedCall, SyscallGateway, SyscallValidationError

logger = logging.getLogger(__name__)
Listener = Callable[[dict], Awaitable[None] | None]


def observation(data: dict) -> dict:
    return {"role": "user", "content": json.dumps({"kernel_observation": data}, ensure_ascii=False)}


def result_event(output: dict) -> Event:
    # Never duplicate tool inputs, file contents or subprocess streams in the timeline.
    fields = {k: output[k] for k in ("ok", "error", "reason", "exit_code", "timed_out", "bytes_written",
                                      "truncated", "deleted") if k in output}
    summary = " ".join(f"{key}={value}" for key, value in fields.items())
    return Event("SYSCALL_RESULT", f"{output['syscall']} {summary}", json.dumps(fields))


class Kernel:
    def __init__(self, storage: StoragePort, llm_driver: BaseLLMDriver, config: KernelConfig | None = None,
                 *, gateway: SyscallGateway | None = None, summarizer: BaseSummarizer | None = None) -> None:
        self.storage = storage
        self.llm_driver = llm_driver
        self.config = config or KernelConfig()
        self.gateway = gateway or SyscallGateway()
        self.memory_manager = MemoryManager(storage, self.config.memory, summarizer)
        self.scheduler = Scheduler()
        self._step_lock = asyncio.Lock()
        self._control_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._booted = False
        self._stopping = False
        self._last_dispatch = 0.0
        self._io_tasks: dict[int, asyncio.Task] = {}
        self._io_failures: list[BaseException] = []
        self._closing = False
        self._inference: dict[int, asyncio.Task] = {}
        self._listeners: list[Listener] = []
        self._notifications: set[asyncio.Future] = set()

    def on_event(self, listener: Listener) -> Callable[[], None]:
        """Subscribe to committed events. The returned function unsubscribes."""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def _notified(self, task: asyncio.Future) -> None:
        self._notifications.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("Async event listener failed", exc_info=task.exception())

    def _publish(self, acb: ACB, events: tuple[Event, ...]) -> None:
        for event in events:
            for listener in tuple(self._listeners):
                try:
                    result = listener(dict(event._asdict(), pid=acb.pid, created_at=acb.updated_at,
                                           status=acb.status.value))
                    if inspect.isawaitable(result):
                        task = asyncio.ensure_future(result)
                        self._notifications.add(task)
                        task.add_done_callback(self._notified)
                except Exception:
                    logger.exception("Event listener failed")

    async def _save(self, before: ACB, after: ACB, *events: Event,
                    messages: list[dict] | None = None) -> ACB:
        """Called under _control_lock. Publish and enqueue only after commit."""
        change = Event("STATE_CHANGE", f"{before.status.value} -> {after.status.value}")
        records = (change, *events)
        if after.status == S.KILLED:
            records += (Event("KILLED", after.error_reason or "Killed"),)
        await self.storage.checkpoint(after, messages, events=records)
        self._committed(after, records)
        return after

    def _committed(self, after: ACB, records: tuple[Event, ...]) -> None:
        if after.status == S.READY:
            self.scheduler.enqueue(after)
        elif after.status == S.KILLED:
            self.scheduler.discard(after.pid)
        self._publish(after, records)
        self._wake.set()

    async def boot(self) -> None:
        async with self._control_lock:
            if self._booted:
                return
            await self.storage.open()
            self.scheduler = Scheduler()
            for acb in await self.storage.list_processes():
                self._last_dispatch = max(self._last_dispatch, acb.last_run_at)
                if acb.status in {S.RUNNING, S.WAITING_IO}:
                    recovered = []
                    if acb.status == S.WAITING_IO:
                        recovered.append(observation({
                            "ok": False, "error": "IO_INTERRUPTED", "outcome_uncertain": True,
                            "message": "Previous syscall execution was interrupted by kernel restart; verify workspace state before retrying.",
                        }))
                    note = "IO_INTERRUPTED - verify workspace" if recovered else "Retry interrupted inference"
                    await self._save(acb, acb.transition(S.READY, pending_syscall_json=None),
                                     Event("RECOVERED", note), messages=recovered)
                    logger.info("Recovered PID %s", acb.pid)
                if acb.status == S.READY:
                    self.scheduler.enqueue(acb)
            self._stopping = False
            self._closing = False
            self._io_failures.clear()
            self._booted = True
            self._wake.set()

    def _require_boot(self) -> None:
        if not self._booted or self._closing:
            raise RuntimeError("Call boot() before operating the kernel")

    async def submit(
        self, goal: str, priority: int | None = None,
        token_budget: int | None = None, max_steps: int | None = None,
    ) -> int:
        async with self._control_lock:
            self._require_boot()
            acb = ACB(
                pid=0, goal=goal,
                priority=self.config.default_priority if priority is None else priority,
                token_budget=self.config.default_token_budget if token_budget is None else token_budget,
                max_steps=self.config.default_max_steps if max_steps is None else max_steps,
            )
            events = (Event("SUBMIT", f"priority={acb.priority} budget={acb.token_budget} "
                                      f"max_steps={acb.max_steps}"),)
            acb = await self.storage.create_process(acb, events=events)
            self.scheduler.enqueue(acb)
            self._publish(acb, events)
            self._wake.set()
            return acb.pid

    async def resume_human(self, pid: int, reply_text: str) -> None:
        async with self._control_lock:
            self._require_boot()
            if not isinstance(reply_text, str):
                raise TypeError("reply_text must be a string")
            acb = await self.storage.get_process(pid)
            if acb.status != S.WAITING_HUMAN:
                raise InvalidStateTransitionError(f"PID {pid} is not WAITING_HUMAN ({acb.status.value})")
            if self._pending_call(acb).spec.kind != "human":
                raise InvalidStateTransitionError("Permission waits require approve_syscall or reject_syscall")
            await self._save(acb, acb.transition(S.READY, pending_syscall_json=None),
                             Event("HUMAN_REPLY", "Reply received"),
                             messages=[{"role": "user", "content": reply_text}])

    async def kill(self, pid: int, reason: str = "USER_KILLED") -> ACB:
        async with self._control_lock:
            self._require_boot()
            acb = await self.storage.get_process(pid)
            killed = acb.transition(S.KILLED, error_reason=reason, pending_syscall_json=None)
            await self._save(acb, killed)
            task = self._inference.get(pid) or self._io_tasks.get(pid)
            if task is not None:
                task.cancel()
        # A tool may need time to reap a subprocess. Never hold the control lock here.
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        return killed

    def _pending_call(self, acb: ACB) -> PreparedCall:
        if acb.status != S.WAITING_HUMAN or acb.pending_syscall_json is None:
            raise InvalidStateTransitionError(f"PID {acb.pid} has no pending human request")
        return self.gateway.prepare(SyscallRequest.model_validate_json(acb.pending_syscall_json))

    async def approve_syscall(self, pid: int, *, wait: bool = True) -> None:
        async with self._control_lock:
            self._require_boot()
            acb = await self.storage.get_process(pid)
            call = self._pending_call(acb)
            if call.spec.kind == "human":
                raise InvalidStateTransitionError("Human questions require resume_human")
            acb = await self._save(acb, acb.transition(S.WAITING_IO), Event("APPROVED", call.spec.name))
            task = self._launch_io(acb, call, approved=True)
        # Execution remains owned by the kernel if the approving UI is cancelled.
        if wait:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise

    async def reject_syscall(self, pid: int, reason: str = "") -> None:
        async with self._control_lock:
            self._require_boot()
            if not isinstance(reason, str):
                raise TypeError("reason must be a string")
            acb = await self.storage.get_process(pid)
            call = self._pending_call(acb)
            if call.spec.kind == "human":
                raise InvalidStateTransitionError("Human questions require resume_human")
            await self._save(acb, acb.transition(S.READY, pending_syscall_json=None),
                             Event("REJECTED", call.spec.name), messages=[observation({
                "ok": False, "syscall": call.spec.name, "error": "SYSCALL_REJECTED", "reason": reason,
            })])

    def _launch_io(self, acb: ACB, call: PreparedCall, *, approved: bool = False) -> asyncio.Task:
        task = asyncio.create_task(self._complete_io(acb.pid, call, approved=approved))
        self._io_tasks[acb.pid] = task

        def done(completed: asyncio.Task) -> None:
            if self._io_tasks.get(acb.pid) is completed:
                del self._io_tasks[acb.pid]
            if not completed.cancelled() and completed.exception() is not None:
                self._io_failures.append(completed.exception())
            self._wake.set()

        task.add_done_callback(done)
        return task

    async def _complete_io(self, pid: int, call: PreparedCall, *, approved: bool) -> None:
        if call.spec.kind == "database":
            async with self._control_lock:
                before = await self.storage.get_process(pid)
                if before.status != S.WAITING_IO:
                    return
                await self._database_call(before, call, approved)
            return
        output = await self.gateway.execute(pid, call, approved=approved)
        async with self._control_lock:
            acb = await self.storage.get_process(pid)
            if acb.status != S.WAITING_IO:
                return
            await self._save(acb, acb.transition(S.READY, pending_syscall_json=None),
                             result_event(output), messages=[observation(output)])

    async def _database_call(self, before: ACB, call: PreparedCall, approved: bool) -> None:
        # A crash must not consume a letter or create a child without also
        # recording the result in the caller's context.
        async with self.storage.transaction() as tx:
            ctx = CallContext(before, self.config, tx)
            output = await self.gateway.execute(before.pid, call, approved=approved, context=ctx)
            after = before.transition(S.READY, pending_syscall_json=None)
            records = (Event("STATE_CHANGE", "WAITING_IO -> READY"), *ctx.events, result_event(output))
            await tx.checkpoint(after, [observation(output)], events=records)
        if ctx.child is not None:
            self._committed(ctx.child, ctx.child_events)
        self._committed(after, records)

    def _check_io_failures(self) -> None:
        if self._io_failures:
            raise self._io_failures.pop(0)

    async def _infer(self, acb: ACB) -> LLMResponse:
        event = await self.memory_manager.maybe_page_out(acb.pid)
        if event:
            self._publish(acb, (event,))
        context = await self.memory_manager.context(acb)
        response = await asyncio.wait_for(
            self.llm_driver.step(context, self.gateway.available_syscalls()), self.config.llm_timeout_seconds
        )
        return LLMResponse.model_validate(response)

    async def step_once(self) -> ACB | None:
        """Serialize dispatch, but release process control during model inference."""
        async with self._step_lock:
            async with self._control_lock:
                self._require_boot()
                pid = self.scheduler.pop()
                if pid is None:
                    return None
                ready = await self.storage.get_process(pid)
                reason = quota_error(ready)
                if reason:
                    return await self._save(ready, ready.transition(S.KILLED, error_reason=reason))
                self._last_dispatch = max(time.time(), self._last_dispatch + 0.000001)
                running = ready.transition(S.RUNNING, last_run_at=self._last_dispatch)
                await self._save(ready, running, Event("INFERENCE", f"Step {ready.step_count + 1}"))
                task = asyncio.create_task(self._infer(running))
                self._inference[pid] = task

            failure = None
            try:
                response = await task
            except asyncio.CancelledError:
                # kill() cancels the child only. Cancelling the kernel itself must
                # still propagate, leaving RUNNING recoverable on next boot.
                current = await self.storage.get_process(pid)
                if current.status == S.KILLED:
                    return current
                raise
            except Exception as exc:
                failure = ("LLM_TIMEOUT" if isinstance(exc, asyncio.TimeoutError)
                           else f"LLM_ERROR:{type(exc).__name__}")
            finally:
                del self._inference[pid]

            async with self._control_lock:
                current = await self.storage.get_process(pid)
                if current.status != S.RUNNING:
                    return current  # A late result may race with kill().
                if failure:
                    return await self._save(current, current.transition(S.KILLED, error_reason=failure),
                                            Event("ERROR", failure))
                return await self._finish_step(current, response)

    async def _finish_step(self, acb: ACB, response: LLMResponse) -> ACB:
        request = response.request
        used, steps = acb.token_used + response.tokens_used, acb.step_count + 1
        changes = {"token_used": used, "step_count": steps}
        content = request.model_dump_json() if request else response.raw_content
        messages = [{"role": "assistant", "content": content}]
        events = []
        call = None
        error = response.format_error
        if request is not None:
            usage = f"step={steps} tokens={response.tokens_used}"
            events.append(Event("SYSCALL_REQUEST", f"{request.syscall[:80]} {usage}"))
            try:
                call = self.gateway.prepare(request)
            except SyscallValidationError as exc:
                error = str(exc)
        if error:
            events.append(Event("ERROR", error))
            messages.append(observation({"ok": False, "error": error,
                                         "message": "Return one valid syscall JSON using the registered argument schema."}))
        if used >= acb.token_budget:
            after = acb.transition(S.KILLED, **changes, error_reason="QUOTA_EXCEEDED")
        elif call is not None and call.spec.kind == "exit":
            output = await self.gateway.execute(acb.pid, call)
            after = acb.transition(S.TERMINATED, **changes, result=output["result"])
            events.extend([result_event(output), Event("EXIT", f"steps={steps} tokens={used}")])
        elif steps >= acb.max_steps:
            after = acb.transition(S.KILLED, **changes, error_reason="MAX_STEPS_EXCEEDED")
        elif call is None:
            after = acb.transition(S.READY, **changes)
        elif self.gateway.needs_approval(call):
            after = acb.transition(S.WAITING_HUMAN, **changes, pending_syscall_json=content)
            kind = "HUMAN_REQUIRED" if call.spec.kind == "human" else "APPROVAL_REQUIRED"
            events.append(Event(kind, call.spec.name))
        elif call.spec.kind in ("io", "database"):
            after = acb.transition(S.WAITING_IO, **changes, pending_syscall_json=content)
        else:
            after = acb.transition(S.READY, **changes)
            output = await self.gateway.execute(acb.pid, call)
            messages.append(observation(output))
            events.append(result_event(output))
        await self._save(acb, after, *events, messages=messages)
        if after.status == S.WAITING_IO:
            self._launch_io(after, call)
        return after

    async def run_until_idle(self) -> None:
        """Drain READY and in-flight I/O work; human-only waits are idle."""
        self._require_boot()
        while not self._stopping:
            self._wake.clear()
            self._check_io_failures()
            if await self.step_once() is None:
                if not self._io_tasks:
                    self._check_io_failures()
                    return
                await self._wake.wait()

    async def run(self) -> None:
        """Background event loop; submit/resume wake it without polling."""
        self._require_boot()
        while not self._stopping:
            self._wake.clear()
            self._check_io_failures()
            if await self.step_once() is None and not self._stopping:
                await self._wake.wait()

    def stop(self) -> None:
        """Stop after the current step; cancel the run task to interrupt inference."""
        self._stopping = True
        self._wake.set()

    async def close(self) -> None:
        self.stop()
        async with self._step_lock:
            async with self._control_lock:
                self._closing = True
            # Drain already authorized tools before closing their checkpoint DB.
            # Each Python tool has its own hard execution timeout.
            await asyncio.gather(*list(self._io_tasks.values()), return_exceptions=True)
            if self._notifications:
                await asyncio.gather(*tuple(self._notifications), return_exceptions=True)
            async with self._control_lock:
                await self.storage.close()
                self._booted = False
