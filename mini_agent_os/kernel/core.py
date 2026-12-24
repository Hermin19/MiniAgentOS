import asyncio
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable

from mini_agent_os.config import KernelConfig
from mini_agent_os.kernel.acb import (
    ACB, InvalidStateTransitionError, ProcessPermissions, ProcessStatus as S, SyscallRequest, TERMINAL, WAITING, utc_now,
)
from mini_agent_os.kernel.memory import MemoryManager
from mini_agent_os.kernel.ports import BaseLLMDriver, BaseSummarizer, Event, LLMNetworkError, LLMResponse, StoragePort, TransactionPort
from mini_agent_os.kernel.scheduler import Scheduler, quota_error
from mini_agent_os.kernel.syscall import CallContext, PreparedCall, SyscallGateway, SyscallValidationError
from mini_agent_os.kernel.waits import evaluate

logger = logging.getLogger(__name__)
Listener = Callable[[dict], Awaitable[None] | None]
Batch = list[tuple[ACB, tuple[Event, ...]]]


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
                 *, gateway: SyscallGateway | None = None, summarizer: BaseSummarizer | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.storage = storage
        self.llm_driver = llm_driver
        self.config = config or KernelConfig()
        self.gateway = gateway or SyscallGateway()
        self.memory_manager = MemoryManager(storage, self.config.memory, summarizer)
        self.clock = clock
        self.scheduler = Scheduler(self.config.scheduler, clock)
        self._slots = asyncio.Semaphore(self.config.scheduler.max_concurrent_llm)
        self._steps: set[asyncio.Task] = set()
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
        batch: Batch = []
        async with self.storage.transaction() as tx:
            after = await self._write(tx, batch, before, after, *events, messages=messages)
        self._publish_batch(batch)
        return after

    async def _write(self, tx: TransactionPort, batch: Batch, before: ACB, after: ACB,
                     *events: Event, messages: list[dict] | None = None) -> ACB:
        """Stage one checkpoint and dependent wakeups. Publish only after commit."""
        waiting = after if after.status in WAITING else before
        if before.pause_requested and (after.status == S.READY or after.status in WAITING):
            after = after.transition(S.PAUSED, pending_syscall_json=None)
            events += (Event("PAUSED", "Paused after current step"),)
        if after.status == S.PAUSED and waiting.status in WAITING:
            request = json.loads(waiting.pending_syscall_json or "{}")
            output = {"ok": False, "syscall": request.get("syscall", waiting.status.value),
                      "error": "WAIT_INTERRUPTED", "reason": "PAUSED"}
            messages = [*(messages or []), observation(output)]
            events += (result_event(output),)
        if after.status == S.READY:
            after = after.model_copy(update={"ready_since": self.clock()})
        records = events
        if before.status != after.status:
            records = (Event("STATE_CHANGE", f"{before.status.value} -> {after.status.value}"), *events)
        if after.status == S.KILLED:
            records += (Event("KILLED", after.error_reason or "Killed"),)
        await tx.checkpoint(after, messages, events=records)
        batch.append((after, records))
        if after.parent_pid and after.status in TERMINAL:
            parent = await tx.get_process(after.parent_pid)
            if after.status == S.KILLED:
                abnormal = Event("CHILD_EXITED_ABNORMALLY", f"pid={after.pid} reason={after.error_reason}")
                await tx.append_events(parent.pid, after.updated_at, (abnormal,))
                batch.append((parent, (abnormal,)))
            if parent.status == S.WAITING_CHILD and parent.wait_target_pid in (None, after.pid):
                await self._check_wait(tx, batch, parent)
        return after

    def _publish_batch(self, batch: Batch) -> None:
        for acb, records in batch:
            self.scheduler.track(acb)
            self._publish(acb, records)
        self._wake.set()

    async def _check_wait(self, tx: TransactionPort, batch: Batch, acb: ACB) -> None:
        output, _ = await evaluate(tx, acb, self.clock())
        if output is None:
            return
        request = json.loads(acb.pending_syscall_json or "{}")
        output["syscall"] = request.get("syscall", acb.status.value)
        event = Event(output.get("event", "WAKE"), output["syscall"])
        await self._write(tx, batch, acb, acb.transition(S.READY, pending_syscall_json=None),
                          event, result_event(output), messages=[observation(output)])

    async def _expire(self) -> None:
        """Recheck due conditions under the same lock used by delivery and exit."""
        now = self.clock()
        due = [pid for pid, deadline in self.scheduler.deadlines.items() if deadline <= now]
        if due:
            batch: Batch = []
            async with self.storage.transaction() as tx:
                for pid in due:
                    acb = await tx.get_process(pid)
                    if acb.status in WAITING:
                        await self._check_wait(tx, batch, acb)
            self._publish_batch(batch)

    async def boot(self) -> None:
        async with self._control_lock:
            if self._booted:
                return
            await self.storage.open()
            try:
                await self._recover()
            except BaseException:
                await self.storage.close()
                raise
            self._stopping = False
            self._closing = False
            self._io_failures.clear()
            self._booted = True
            self._wake.set()

    async def _recover(self) -> None:
        self.scheduler = Scheduler(self.config.scheduler, self.clock)
        for acb in await self.storage.list_processes():
            self._last_dispatch = max(self._last_dispatch, acb.last_run_at)
            self.scheduler.track(acb)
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
            elif acb.status in WAITING:
                batch: Batch = []
                async with self.storage.transaction() as tx:
                    await self._check_wait(tx, batch, acb)
                self._publish_batch(batch)

    def _require_boot(self) -> None:
        if not self._booted or self._closing:
            raise RuntimeError("Call boot() before operating the kernel")

    async def submit(
        self, goal: str, priority: int | None = None,
        token_budget: int | None = None, max_steps: int | None = None,
        *, permissions: ProcessPermissions | dict[str, bool] | None = None,
    ) -> int:
        async with self._control_lock:
            self._require_boot()
            acb = ACB(
                pid=0, goal=goal, ready_since=self.clock(),
                permissions=ProcessPermissions() if permissions is None else ProcessPermissions.model_validate(permissions),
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

    async def pause(self, pid: int) -> ACB:
        async with self._control_lock:
            self._require_boot()
            acb = await self.storage.get_process(pid)
            if acb.status in {S.RUNNING, S.WAITING_IO}:
                if acb.pause_requested:
                    raise InvalidStateTransitionError("Pause already requested")
                pending = acb.model_copy(update={"pause_requested": True, "updated_at": utc_now()})
                return await self._save(acb, pending, Event("PAUSE_REQUESTED", "Pause after current step"))
            return await self._save(acb, acb.transition(S.PAUSED, pending_syscall_json=None),
                                    Event("PAUSED", f"Paused from {acb.status.value}"))

    async def resume(self, pid: int) -> ACB:
        async with self._control_lock:
            self._require_boot()
            acb = await self.storage.get_process(pid)
            if acb.status != S.PAUSED:
                raise InvalidStateTransitionError(f"PID {pid} is not PAUSED")
            return await self._save(acb, acb.transition(S.READY), Event("RESUMED", "Restored to ready queue"))

    async def kill_tree(self, pid: int, reason: str = "USER_KILLED_TREE") -> list[int]:
        batch: Batch = []
        victims = []
        async with self._control_lock:
            self._require_boot()
            async with self.storage.transaction() as tx:
                tree = await tx.descendants(pid)
                if not tree:
                    raise KeyError(f"Unknown PID {pid}")
                for acb in tree:
                    if acb.status not in TERMINAL:
                        await self._write(tx, batch, acb, acb.transition(S.KILLED, error_reason=reason))
                        victims.append(acb.pid)
                if not victims:
                    raise InvalidStateTransitionError("No active process in subtree")
            self._publish_batch(batch)
            tasks = [task for victim in victims for task in
                     (self._inference.get(victim), self._io_tasks.get(victim)) if task is not None]
            for task in tasks:
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return victims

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
            if self.gateway.permission_error(acb.permissions, call):
                raise InvalidStateTransitionError("Process lacks permission for the pending syscall")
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
        audit = (call.spec.audit(output),) if output["ok"] and call.spec.audit else ()
        async with self._control_lock:
            acb = await self.storage.get_process(pid)
            if acb.status != S.WAITING_IO:
                return
            await self._save(acb, acb.transition(S.READY, pending_syscall_json=None),
                             *audit, result_event(output), messages=[observation(output)])

    async def _database_call(self, before: ACB, call: PreparedCall, approved: bool) -> None:
        # A crash must not consume a letter or create a child without also
        # recording the result in the caller's context.
        batch: Batch = []
        async with self.storage.transaction() as tx:
            ctx = CallContext(before, self.config, tx, now=self.clock())
            output = await self.gateway.execute(before.pid, call, approved=approved, context=ctx)
            after = before.transition(S.READY, pending_syscall_json=None)
            if ctx.child is not None:
                batch.append((ctx.child, ctx.child_events))
            await self._write(tx, batch, before, after, *ctx.events, result_event(output),
                              messages=[observation(output)])
            if ctx.recipient is not None:
                recipient = await tx.get_process(ctx.recipient)
                if recipient.status == S.WAITING_MSG:
                    await self._check_wait(tx, batch, recipient)
        self._publish_batch(batch)

    def _check_io_failures(self) -> None:
        if self._io_failures:
            raise self._io_failures.pop(0)

    async def _infer(self, acb: ACB) -> LLMResponse:
        event = await self.memory_manager.maybe_page_out(acb.pid)
        if event:
            self._publish(acb, (event,))
        context = await self.memory_manager.context(acb)

        async def emit(event: Event) -> None:
            async with self._control_lock:
                current = await self.storage.get_process(acb.pid)
                if current.status != S.RUNNING:
                    raise asyncio.CancelledError
                await self._save(current, current, event)

        response = await asyncio.wait_for(
            self.llm_driver.step_with_events(context, self.gateway.available_syscalls(acb.permissions), emit),
            self.config.llm_timeout_seconds,
        )
        return LLMResponse.model_validate(response)

    async def step_once(self) -> ACB | None:
        """Reserve one slot. Only dispatch and settlement hold the control lock."""
        async with self._slots:
            async with self._control_lock:
                self._require_boot()
                await self._expire()
                pid = self.scheduler.pop()
                if pid is None:
                    return None
                batch: Batch = []
                async with self.storage.transaction() as tx:
                    ready = await tx.get_process(pid)
                    reason = quota_error(ready)
                    if self.config.scheduler.shared_tree_budget and await tx.tree_remaining(ready.root_pid) <= 0:
                        reason = "QUOTA_EXCEEDED"
                    if reason:
                        running = await self._write(tx, batch, ready, ready.transition(S.KILLED, error_reason=reason))
                    else:
                        self._last_dispatch = max(self.clock(), self._last_dispatch + 0.000001)
                        running = ready.transition(S.RUNNING, last_run_at=self._last_dispatch)
                        await self._write(tx, batch, ready, running, Event("INFERENCE", f"Step {ready.step_count + 1}"))
                self._publish_batch(batch)
                if reason:
                    return running
                task = asyncio.create_task(self._infer(running))
                self._inference[pid] = task

            failure = None
            diagnostic = None
            try:
                response = await task
            except asyncio.CancelledError:
                # kill() cancels the child only. Cancelling the kernel itself must
                # still propagate, leaving RUNNING recoverable on next boot.
                current = await self.storage.get_process(pid)
                if current.status == S.KILLED:
                    return current
                raise
            except LLMNetworkError as exc:
                diagnostic = exc.diagnostic
                failure = f"LLM_ERROR:{diagnostic.category}"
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
                    event = (Event("ERROR", f"{failure} — {diagnostic.sanitized_message}", diagnostic.model_dump_json())
                             if diagnostic else Event("ERROR", failure))
                    return await self._save(current, current.transition(S.KILLED, error_reason=failure),
                                            event)
                return await self._finish_step(current, response)

    async def _finish_step(self, acb: ACB, response: LLMResponse) -> ACB:
        batch: Batch = []
        policy = self.config.scheduler
        async with self.storage.transaction() as tx:
            exhausted = policy.shared_tree_budget and await tx.tree_remaining(acb.root_pid) <= response.tokens_used
            after, call = await self._settle(tx, batch, acb, response, exhausted)
            if exhausted and policy.cascade_on_quota:
                # Let in-flight model calls settle their actual usage. Each will
                # see the exhausted pool before any further tool is dispatched.
                for member in await tx.descendants(acb.root_pid):
                    if member.status not in TERMINAL and member.status != S.RUNNING:
                        current = await tx.get_process(member.pid)
                        await self._write(tx, batch, current, current.transition(S.KILLED, error_reason="QUOTA_EXCEEDED"))
        self._publish_batch(batch)
        for member, _ in batch:
            if member.status == S.KILLED and member.pid in self._io_tasks:
                self._io_tasks[member.pid].cancel()
        if after.status == S.WAITING_IO:
            self._launch_io(after, call)
        return after

    async def _settle(self, tx: TransactionPort, batch: Batch, acb: ACB,
                      response: LLMResponse, exhausted: bool) -> tuple[ACB, PreparedCall | None]:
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
        denial = self.gateway.permission_error(acb.permissions, call) if call else None
        if denial:
            name = call.spec.name
            missing = denial.get("missing")
            summary = f"{name} requires {', '.join(missing)}" if missing else f"{name} {denial['error']}"
            details = {"syscall": name, **denial}
            events.append(Event("PERMISSION_DENIED", summary, json.dumps(details)))
            messages.append(observation({"ok": False, **details}))
            call = None
        if exhausted or used >= acb.token_budget:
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
        elif call.spec.kind == "sync":
            spec = self.gateway.wait_spec(call)
            now = self.clock()
            waiting = acb.transition(spec.status, **changes, wait_until=now + spec.seconds,
                                     wait_target_pid=spec.child_pid, pending_syscall_json=content)
            output, snapshot = await evaluate(tx, waiting, now, starting=True)
            if output is None:
                after = waiting.model_copy(update={"wait_children_json": snapshot})
                events.append(Event("WAIT", f"{call.spec.name} until={waiting.wait_until}"))
            else:
                after = acb.transition(S.READY, **changes)
                output["syscall"] = call.spec.name
                messages.append(observation(output))
                events.append(result_event(output))
        elif call.spec.kind in ("io", "database"):
            after = acb.transition(S.WAITING_IO, **changes, pending_syscall_json=content)
        else:
            after = acb.transition(S.READY, **changes)
            output = await self.gateway.execute(acb.pid, call)
            messages.append(observation(output))
            events.append(result_event(output))
        return await self._write(tx, batch, acb, after, *events, messages=messages), call

    async def run_until_idle(self) -> None:
        """Drain runnable steps, tools and timers. Paused and human waits are idle."""
        await self._drive(continuous=False)

    async def run(self) -> None:
        await self._drive(continuous=True)

    def _step_done(self, task: asyncio.Task) -> None:
        self._steps.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self._io_failures.append(task.exception())
        self._wake.set()

    async def _drive(self, *, continuous: bool) -> None:
        self._require_boot()
        try:
            while not self._stopping:
                self._wake.clear()
                self._check_io_failures()
                async with self._control_lock:
                    await self._expire()
                    if self._stopping:
                        break
                    free = self.config.scheduler.max_concurrent_llm - len(self._steps)
                    for _ in range(min(free, len(self.scheduler))):
                        step = asyncio.create_task(self.step_once())
                        self._steps.add(step)
                        step.add_done_callback(self._step_done)
                    delay = self.scheduler.next_timeout()
                    if not continuous and not self._steps and not self._io_tasks and delay is None:
                        self._check_io_failures()
                        return
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            for task in self._steps:
                task.cancel()
            raise
        finally:
            await asyncio.gather(*tuple(self._steps), return_exceptions=True)

    def stop(self) -> None:
        """Stop dispatching after the current steps."""
        self._stopping = True
        self._wake.set()

    async def close(self) -> None:
        self.stop()
        await asyncio.gather(*tuple(self._steps), return_exceptions=True)
        async with self._control_lock:
            self._closing = True
        await asyncio.gather(*tuple(self._io_tasks.values()), return_exceptions=True)
        if self._notifications:
            await asyncio.gather(*tuple(self._notifications), return_exceptions=True)
        async with self._control_lock:
            await self.storage.close()
            self._booted = False
