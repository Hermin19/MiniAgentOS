import asyncio
import json
import logging
import time

from mini_agent_os.config import KernelConfig
from mini_agent_os.kernel.acb import ACB, InvalidStateTransitionError, ProcessStatus as S
from mini_agent_os.kernel.ports import BaseLLMDriver, LLMResponse, StoragePort
from mini_agent_os.kernel.scheduler import Scheduler, quota_error

logger = logging.getLogger(__name__)

AVAILABLE_SYSCALLS = [
    {"name": "sys_noop", "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "sys_ask_human", "parameters": {
        "type": "object", "properties": {"question": {"type": "string"}}, "additionalProperties": False,
    }},
    {"name": "sys_exit", "parameters": {
        "type": "object", "properties": {"result": {"type": "string"}}, "required": ["result"],
        "additionalProperties": False,
    }},
]


class Kernel:
    def __init__(self, storage: StoragePort, llm_driver: BaseLLMDriver, config: KernelConfig | None = None) -> None:
        self.storage = storage
        self.llm_driver = llm_driver
        self.config = config or KernelConfig()
        self.scheduler = Scheduler()
        self._step_lock = asyncio.Lock()
        self._control_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._booted = False
        self._stopping = False
        self._last_dispatch = 0.0

    async def boot(self) -> None:
        async with self._control_lock:
            if self._booted:
                return
            await self.storage.open()
            self.scheduler = Scheduler()
            for acb in await self.storage.list_processes():
                self._last_dispatch = max(self._last_dispatch, acb.last_run_at)
                if acb.status in {S.RUNNING, S.WAITING_IO}:
                    acb = acb.transition(S.READY)
                    await self.storage.checkpoint(acb)
                    logger.info("Recovered PID %s", acb.pid)
                if acb.status == S.READY:
                    self.scheduler.enqueue(acb)
            self._stopping = False
            self._booted = True
            self._wake.set()

    def _require_boot(self) -> None:
        if not self._booted:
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
            acb = acb.transition(S.READY, pending_syscall_json=None)
            await self.storage.checkpoint(acb, [{"role": "user", "content": reply_text}])
            self.scheduler.enqueue(acb)
            self._wake.set()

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
                    self.llm_driver.step(context, AVAILABLE_SYSCALLS), self.config.llm_timeout_seconds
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
            messages = [{"role": "assistant", "content": request.model_dump_json()}]
            if used >= acb.token_budget:
                acb = acb.transition(S.KILLED, **changes, error_reason="QUOTA_EXCEEDED")
            elif request.syscall == "sys_exit" and set(request.args) == {"result"} and isinstance(request.args["result"], str):
                acb = acb.transition(S.TERMINATED, **changes, result=request.args["result"])
            elif steps >= acb.max_steps:
                acb = acb.transition(S.KILLED, **changes, error_reason="MAX_STEPS_EXCEEDED")
            elif request.syscall == "sys_ask_human" and set(request.args) <= {"question"} and isinstance(request.args.get("question", ""), str):
                acb = acb.transition(S.WAITING_HUMAN, **changes, pending_syscall_json=request.model_dump_json())
            else:
                acb = acb.transition(S.READY, **changes)
                if request.syscall == "sys_noop" and not request.args:
                    observation = {"ok": True, "syscall": request.syscall}
                else:
                    observation = {"ok": False, "error": "UNKNOWN_SYSCALL_OR_INVALID_ARGS", "syscall": request.syscall}
                messages.append({"role": "user", "content": json.dumps({"kernel_observation": observation})})
            await self.storage.checkpoint(acb, messages)
            logger.info("PID %s step=%s syscall=%s state=%s tokens=%s", pid, steps, request.syscall, acb.status.value, used)
            if acb.status == S.READY:
                self.scheduler.enqueue(acb)
                self._wake.set()
            return acb

    async def run_until_idle(self) -> None:
        """Drain runnable work; human waits are idle, not completed tasks."""
        self._require_boot()
        while not self._stopping and await self.step_once() is not None:
            pass

    async def run(self) -> None:
        """Background event loop; submit/resume wake it without polling."""
        self._require_boot()
        while not self._stopping:
            self._wake.clear()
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
                await self.storage.close()
                self._booted = False
