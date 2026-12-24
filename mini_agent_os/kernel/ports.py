"""Dependency contracts shared by the kernel and adapters."""
from abc import ABC, abstractmethod
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from mini_agent_os.kernel.acb import ACB, SyscallRequest


class LLMResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    request: SyscallRequest
    tokens_used: int = Field(ge=0, strict=True)


class BaseLLMDriver(ABC):
    @abstractmethod
    async def step(self, messages: list[dict], available_syscalls: list[dict]) -> LLMResponse:
        """Return one validated syscall and its reported total token consumption."""
        raise NotImplementedError


class StoragePort(Protocol):
    async def open(self) -> None: ...
    async def close(self) -> None: ...
    async def create_process(self, acb: ACB) -> ACB: ...
    async def get_process(self, pid: int) -> ACB: ...
    async def list_processes(self) -> list[ACB]: ...
    async def get_messages(self, pid: int) -> list[dict]: ...
    async def checkpoint(self, acb: ACB, messages: list[dict] | None = None) -> None: ...
