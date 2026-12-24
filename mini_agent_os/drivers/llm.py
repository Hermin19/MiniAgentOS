import asyncio
import json
from collections.abc import Mapping, Sequence

from mini_agent_os.kernel.acb import SyscallRequest
from mini_agent_os.kernel.ports import BaseLLMDriver, LLMResponse

__all__ = ["BaseLLMDriver", "LLMResponse", "MockLLMDriver"]


class MockLLMDriver(BaseLLMDriver):
    """Per-PID scripts use durable step_count, so a new mock resumes correctly.

    Alternatively sequence is consumed in global call order (instance-local).
    The first system message carries JSON mini_agent_os metadata.
    """

    def __init__(
        self,
        scripts: Mapping[int, Sequence[LLMResponse]] | None = None,
        *,
        sequence: Sequence[LLMResponse] | None = None,
        default_script: Sequence[LLMResponse] | None = None,
        delay: float = 0.0,
        repeat_last: bool = False,
    ) -> None:
        if delay < 0:
            raise ValueError("delay must be nonnegative")
        if sequence is not None and (scripts is not None or default_script is not None):
            raise ValueError("Choose global sequence or per-process scripts")
        self.scripts = {pid: list(script) for pid, script in (scripts or {}).items()}
        self.sequence = list(sequence) if sequence is not None else None
        self.default_script = list(default_script) if default_script is not None else [
            LLMResponse(request=SyscallRequest(syscall="sys_exit", args={"result": "done"}), tokens_used=1)
        ]
        if not self.default_script or any(not script for script in self.scripts.values()):
            raise ValueError("Scripts must not be empty")
        if self.sequence == []:
            raise ValueError("Sequence must not be empty")
        self.delay = delay
        self.repeat_last = repeat_last
        self.calls: list[int] = []
        self._cursor = 0

    async def step(self, messages: list[dict], available_syscalls: list[dict]) -> LLMResponse:
        context = json.loads(messages[0]["content"])["mini_agent_os"]
        pid = context["pid"]
        await asyncio.sleep(self.delay)
        self.calls.append(pid)
        if self.sequence is not None:
            script, index = self.sequence, self._cursor
            self._cursor += 1
        else:
            script, index = self.scripts.get(pid, self.default_script), context["step_count"]
        if index >= len(script):
            if not self.repeat_last:
                raise RuntimeError(f"Mock script exhausted for PID {pid} at step {index}")
            index = len(script) - 1
        return script[index].model_copy(deep=True)
