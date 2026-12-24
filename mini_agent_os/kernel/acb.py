from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ProcessStatus(str, Enum):
    READY = "READY"
    RUNNING = "RUNNING"
    WAITING_IO = "WAITING_IO"
    WAITING_HUMAN = "WAITING_HUMAN"
    TERMINATED = "TERMINATED"
    KILLED = "KILLED"


S = ProcessStatus
LEGAL_TRANSITIONS: dict[ProcessStatus, frozenset[ProcessStatus]] = {
    S.READY: frozenset({S.RUNNING, S.KILLED}),
    S.RUNNING: frozenset({S.READY, S.WAITING_IO, S.WAITING_HUMAN, S.TERMINATED, S.KILLED}),
    S.WAITING_IO: frozenset({S.READY, S.WAITING_HUMAN, S.KILLED}),
    S.WAITING_HUMAN: frozenset({S.READY, S.WAITING_IO, S.KILLED}),
    S.TERMINATED: frozenset(),
    S.KILLED: frozenset(),
}


class InvalidStateTransitionError(ValueError):
    pass


class SyscallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # Optional public action label, never a request for hidden chain of thought.
    thought: str = ""
    syscall: str = Field(min_length=1)
    args: dict[str, Any] = Field(default_factory=dict)


class ACB(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    pid: int = Field(ge=0, strict=True)
    parent_pid: int | None = Field(default=None, gt=0, strict=True)
    goal: str = Field(min_length=1, strict=True)
    status: ProcessStatus = S.READY
    priority: int = Field(default=5, ge=0, strict=True)
    token_used: int = Field(default=0, ge=0, strict=True)
    token_budget: int = Field(default=5000, ge=0, strict=True)
    step_count: int = Field(default=0, ge=0, strict=True)
    max_steps: int = Field(default=20, ge=0, strict=True)
    pending_syscall_json: str | None = None
    result: str | None = None
    error_reason: str | None = None
    last_run_at: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)

    def transition(self, target: ProcessStatus, **changes: Any) -> "ACB":
        if target not in LEGAL_TRANSITIONS[self.status]:
            raise InvalidStateTransitionError(f"PID {self.pid}: {self.status.value} -> {target.value}")
        if "status" in changes:
            raise ValueError("Use target to change status")
        return ACB.model_validate({
            **self.model_dump(), **changes, "status": target, "updated_at": utc_now()
        })
