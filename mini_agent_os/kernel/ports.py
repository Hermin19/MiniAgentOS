"""Dependency contracts shared by the kernel and adapters."""
from abc import ABC, abstractmethod
from typing import NamedTuple, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mini_agent_os.kernel.acb import ACB, SyscallRequest


class LLMResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    request: SyscallRequest | None = None
    tokens_used: int = Field(ge=0, strict=True)
    format_error: str | None = None
    raw_content: str = ""
    tokens_estimated: bool = False

    @model_validator(mode="after")
    def validate_outcome(self) -> "LLMResponse":
        if (self.request is None) == (self.format_error is None):
            raise ValueError("Exactly one of request or format_error is required")
        return self


class BaseLLMDriver(ABC):
    @abstractmethod
    async def step(self, messages: list[dict], available_syscalls: list[dict]) -> LLMResponse:
        """Return one validated syscall and its reported total token consumption."""
        raise NotImplementedError


class Event(NamedTuple):
    event_type: str
    summary: str
    detail_json: str | None = None


class StoragePort(Protocol):
    async def open(self) -> None: ...
    async def close(self) -> None: ...
    async def create_process(self, acb: ACB, *, events: tuple[Event, ...] = ()) -> ACB: ...
    async def get_process(self, pid: int) -> ACB: ...
    async def list_processes(self) -> list[ACB]: ...
    async def get_messages(self, pid: int) -> list[dict]: ...
    async def get_events(self, pid: int, limit: int = 50) -> list[dict]: ...
    async def checkpoint(self, acb: ACB, messages: list[dict] | None = None,
                         *, events: tuple[Event, ...] = ()) -> None: ...
