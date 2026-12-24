import asyncio
import json
import logging
import time

from mini_agent_os.config import KernelConfig
from mini_agent_os.kernel.acb import ACB, InvalidStateTransitionError, ProcessStatus as S
from mini_agent_os.kernel.ports import BaseLLMDriver, LLMResponse, StoragePort
from mini_agent_os.kernel.scheduler import Scheduler, quota_error
from mini_agent_os.kernel.syscall import PreparedCall, SyscallGateway, SyscallValidationError
from mini_agent_os.kernel.acb import SyscallRequest

logger = logging.getLogger(__name__)

def observation(data: dict) -> dict:
    return {"role": "user", "content": json.dumps({"kernel_observation": data}, ensure_ascii=False)}


class Kernel:
    def __init__(self, storage: StoragePort, llm_driver: BaseLLMDriver, config: KernelConfig | None = None,
                 *, gateway: SyscallGateway | None = None) -> None:
        self.storage = storage
        self.llm_driver = llm_driver
        self.config = config or KernelConfig()
        self.gateway = gateway or SyscallGateway()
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
                    acb = acb.transition(S.READY, pending_syscall_json=None)
                    await self.storage.checkpoint(acb, recovered)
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
            acb = await self.storage.create_process(acb)
            self.scheduler.enqueue(acb)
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
            acb = acb.transition(S.READY, pending_syscall_json=None)
            await self.storage.checkpoint(acb, [{"role": "user", "content": reply_text}])
            self.scheduler.enqueue(acb)
            self._wake.set()

    def _pending_call(self, acb: ACB) -> PreparedCall:
        if acb.status != S.WAITING_HUMAN or acb.pending_syscall_json is None:
            raise InvalidStateTransitionError(f"PID {acb.pid} has no pending human request")
        return self.gateway.prepare(SyscallRequest.model_validate_json(acb.pending_syscall_json))

    async def approve_syscall(self, pid: int) -> None:
        async with self._control_lock:
            self._require_boot()
            acb = await self.storage.get_process(pid)
            call = self._pending_call(acb)
            if call.spec.kind == "human":
                raise InvalidStateTransitionError("Human questions require resume_human")
            acb = acb.transition(S.WAITING_IO)
            await self.storage.checkpoint(acb)
            task = self._launch_io(acb, call, approved=True)
        # Execution remains owned by the kernel if the approving UI is cancelled.
        await asyncio.shield(task)

    async def reject_syscall(self, pid: int, reason: str = "") -> None:
        async with self._control_lock:
            self._require_boot()
            if not isinstance(reason, str):
                raise TypeError("reason must be a string")
            acb = await self.storage.get_process(pid)
            call = self._pending_call(acb)
            if call.spec.kind == "human":
                raise InvalidStateTransitionError("Human questions require resume_human")
            acb = acb.transition(S.READY, pending_syscall_json=None)
            await self.storage.checkpoint(acb, [observation({
                "ok": False, "syscall": call.spec.name, "error": "SYSCALL_REJECTED", "reason": reason,
            })])
            self.scheduler.enqueue(acb)
            self._wake.set()

    def _launch_io(self, acb: ACB, call: PreparedCall, *, approved: bool = False) -> asyncio.Task:
        task = asyncio.create_task(self._complete_io(acb.pid, call, approved=approved))
        self._io_tasks[acb.pid] = task

        def done(completed: asyncio.Task) -> None:
            self._io_tasks.pop(acb.pid, None)
            if not completed.cancelled() and completed.exception() is not None:
                self._io_failures.append(completed.exception())
            self._wake.set()

        task.add_done_callback(done)
        return task

    async def _complete_io(self, pid: int, call: PreparedCall, *, approved: bool) -> None:
        output = await self.gateway.execute(pid, call, approved=approved)
        async with self._control_lock:
            acb = await self.storage.get_process(pid)
            acb = acb.transition(S.READY, pending_syscall_json=None)
            await self.storage.checkpoint(acb, [observation(output)])
            self.scheduler.enqueue(acb)
            self._wake.set()

    def _check_io_failures(self) -> None:
        if self._io_failures:
            raise self._io_failures.pop(0)

    async def step_once(self) -> ACB | None:
        """Dispatch one PID. None means no READY work, including human-only waits."""
        async with self._step_lock:
            self._require_boot()
            pid = self.scheduler.pop()
            if pid is None:
                return None
            acb = await self.storage.get_process(pid)
            reason = quota_error(acb)
            if reason:
                acb = acb.transition(S.KILLED, error_reason=reason)
                await self.storage.checkpoint(acb)
                return acb
            # A persisted logical timestamp also preserves ordering after restart
            # and avoids a wall-clock adjustment repeatedly favoring one PID.
            self._last_dispatch = max(time.time(), self._last_dispatch + 0.000001)
            acb = acb.transition(S.RUNNING, last_run_at=self._last_dispatch)
            await self.storage.checkpoint(acb)
            history = await self.storage.get_messages(pid)
            context = [{"role": "system", "content": json.dumps({
                "mini_agent_os": {"pid": pid, "step_count": acb.step_count},
                "instruction": "Return exactly one syscall JSON. Leave thought empty or use a brief public action label.",
            })}]
            context.extend({"role": m["role"], "content": m["content"]} for m in history if not m["is_paged_out"])
            try:
                response = await asyncio.wait_for(
                    self.llm_driver.step(context, self.gateway.available_syscalls()), self.config.llm_timeout_seconds
                )
                response = LLMResponse.model_validate(response)
            except asyncio.CancelledError:
                # Keep the durable RUNNING checkpoint. boot() retries this step.
                raise
            except Exception as exc:
                reason = "LLM_TIMEOUT" if isinstance(exc, asyncio.TimeoutError) else f"LLM_ERROR:{type(exc).__name__}"
                acb = acb.transition(S.KILLED, error_reason=reason)
                await self.storage.checkpoint(acb)
                logger.warning("PID %s stopped: %s", pid, reason)
                return acb

            request = response.request
            used, steps = acb.token_used + response.tokens_used, acb.step_count + 1
            changes = {"token_used": used, "step_count": steps}
            messages = [{"role": "assistant", "content": request.model_dump_json() if request else response.raw_content}]
            call = None
            error = response.format_error
            if request is not None:
                try:
                    call = self.gateway.prepare(request)
                except SyscallValidationError as exc:
                    error = str(exc)
            if error:
                messages.append(observation({"ok": False, "error": error,
                                             "message": "Return one valid syscall JSON using the registered argument schema."}))
            if used >= acb.token_budget:
                acb = acb.transition(S.KILLED, **changes, error_reason="QUOTA_EXCEEDED")
            elif call is not None and call.spec.kind == "exit":
                output = await self.gateway.execute(pid, call)
                acb = acb.transition(S.TERMINATED, **changes, result=output["result"])
            elif steps >= acb.max_steps:
                acb = acb.transition(S.KILLED, **changes, error_reason="MAX_STEPS_EXCEEDED")
            elif call is None:
                acb = acb.transition(S.READY, **changes)
            elif self.gateway.needs_approval(call):
                acb = acb.transition(S.WAITING_HUMAN, **changes, pending_syscall_json=request.model_dump_json())
            elif call.spec.kind == "io":
                acb = acb.transition(S.WAITING_IO, **changes, pending_syscall_json=request.model_dump_json())
            else:
                acb = acb.transition(S.READY, **changes)
                messages.append(observation(await self.gateway.execute(pid, call)))
            await self.storage.checkpoint(acb, messages)
            logger.info("PID %s step=%s syscall=%s state=%s tokens=%s", pid, steps,
                        request.syscall if request else "INVALID_JSON", acb.status.value, used)
            if acb.status == S.WAITING_IO:
                self._launch_io(acb, call)
            if acb.status == S.READY:
                self.scheduler.enqueue(acb)
                self._wake.set()
            return acb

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
            self._closing = True
            # Drain already authorized tools before closing their checkpoint DB.
            # Each Python tool has its own hard execution timeout.
            await asyncio.gather(*list(self._io_tasks.values()), return_exceptions=True)
            async with self._control_lock:
                await self.storage.close()
                self._booted = False
