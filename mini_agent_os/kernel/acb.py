from datetime import datetime, timezone
from enum import Enum
from typing import Literal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ProcessStatus(str, Enum):
    READY = "READY"
    RUNNING = "RUNNING"
    WAITING_IO = "WAITING_IO"
    WAITING_HUMAN = "WAITING_HUMAN"
    WAITING_CHILD = "WAITING_CHILD"
    WAITING_MSG = "WAITING_MSG"
    SLEEPING = "SLEEPING"
    PAUSED = "PAUSED"
    TERMINATED = "TERMINATED"
    KILLED = "KILLED"


S = ProcessStatus
WAITING = frozenset({S.WAITING_CHILD, S.WAITING_MSG, S.SLEEPING})
TERMINAL = frozenset({S.KILLED, S.TERMINATED})
LEGAL_TRANSITIONS: dict[ProcessStatus, frozenset[ProcessStatus]] = {
    S.READY: frozenset({S.RUNNING, S.KILLED, S.PAUSED}),
    S.RUNNING: WAITING | TERMINAL | {S.READY, S.WAITING_IO, S.WAITING_HUMAN, S.PAUSED},
    S.WAITING_IO: frozenset({S.READY, S.WAITING_HUMAN, S.KILLED, S.PAUSED}),
    **{status: frozenset({S.READY, S.PAUSED, S.KILLED}) for status in WAITING},
    S.PAUSED: frozenset({S.READY, S.KILLED}),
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


Capability = Literal["fs_read", "fs_write", "exec_python", "spawn", "ipc", "file_share"]


class ProcessPermissions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    fs_read: bool = True
    fs_write: bool = True
    exec_python: bool = True
    spawn: bool = True
    ipc: bool = True
    file_share: bool = True

    def for_child(self, requested: dict[Capability, bool] | None) -> "ProcessPermissions":
        inherited = self.model_dump()
        overrides = requested or {}
        if any(enabled and not inherited[name] for name, enabled in overrides.items()):
            raise PermissionError("PRIVILEGE_ESCALATION_DENIED")
        return ProcessPermissions(**{name: allowed and overrides.get(name, True)
                                     for name, allowed in inherited.items()})


class ACB(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    pid: int = Field(ge=0, strict=True)
    parent_pid: int | None = Field(default=None, gt=0, strict=True)
    root_pid: int | None = Field(default=None, gt=0, strict=True)
    ready_since: float = Field(default=0, allow_inf_nan=False)
    wait_target_pid: int | None = None
    wait_until: float | None = Field(default=None, allow_inf_nan=False)
    wait_children_json: str | None = None
    pause_requested: bool = False
    permissions: ProcessPermissions = Field(default_factory=ProcessPermissions)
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
        if target not in WAITING:
            changes.update(wait_target_pid=None, wait_until=None, wait_children_json=None)
        if target not in {S.RUNNING, S.WAITING_IO, S.WAITING_HUMAN}:
            changes["pause_requested"] = False
        if target in TERMINAL:
            changes["pending_syscall_json"] = None
        return ACB.model_validate({
            **self.model_dump(), **changes, "status": target, "updated_at": utc_now()
        })
