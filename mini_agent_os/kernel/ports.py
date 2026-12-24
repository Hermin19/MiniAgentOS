"""Dependency contracts shared by the kernel and adapters."""
from abc import ABC, abstractmethod
from typing import AsyncContextManager, Awaitable, Callable, NamedTuple, Protocol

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


class NetworkDiagnostic(BaseModel):
    model_config = ConfigDict(frozen=True)

    category: str
    sanitized_message: str
    endpoint: str
    proxy_used: str | None


class ConnectivityReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: bool
    latency_ms: float
    category: str | None = None
    sanitized_message: str
    endpoint: str
    proxy_used: str | None


class LLMNetworkError(RuntimeError):
    def __init__(self, diagnostic: NetworkDiagnostic) -> None:
        super().__init__(diagnostic.sanitized_message)
        self.diagnostic = diagnostic


class BaseLLMDriver(ABC):
    @abstractmethod
    async def step(self, messages: list[dict], available_syscalls: list[dict]) -> LLMResponse:
        """Return one validated syscall and its reported total token consumption."""
        raise NotImplementedError

    async def step_with_events(self, messages: list[dict], available_syscalls: list[dict],
                               emit: Callable[["Event"], Awaitable[None]]) -> LLMResponse:
        return await self.step(messages, available_syscalls)


class Event(NamedTuple):
    event_type: str
    summary: str
    detail_json: str | None = None


class BaseSummarizer(ABC):
    @abstractmethod
    async def summarize(self, messages: list[dict]) -> str:
        """Summarize a chronological page without changing the originals."""


class Checkpoints(Protocol):
    async def create_process(self, acb: ACB, *, events: tuple[Event, ...] = ()) -> ACB: ...
    async def checkpoint(self, acb: ACB, messages: list[dict] | None = None,
                         *, events: tuple[Event, ...] = ()) -> None: ...


class TransactionPort(Checkpoints, Protocol):
    async def get_process(self, pid: int) -> ACB: ...
    async def descendants(self, pid: int) -> list[ACB]: ...
    async def tree_remaining(self, root_pid: int) -> int: ...
    async def process_counts(self, pid: int) -> dict: ...
    async def grant_file(self, owner_pid: int, target_pid: int, rel_path: str) -> dict | None: ...
    async def list_file_grants(self, target_pid: int) -> list[dict]: ...
    async def append_events(self, pid: int, timestamp: str, events: tuple[Event, ...]) -> None: ...
    async def spawn_limits(self, pid: int) -> tuple[int, int]: ...
    async def list_children(self, pid: int) -> list[dict]: ...
    async def send_msg(self, pid: int, to_pid: int, payload: str) -> int | None: ...
    async def read_msg(self, pid: int, limit: int) -> list[dict]: ...
    async def recall(self, pid: int, page_id: int | None, terms: list[str], limit: int) -> list[dict]: ...


class StoragePort(Checkpoints, Protocol):
    async def get_file_grant(self, target_pid: int, grant_id: int) -> dict | None: ...
    async def open(self) -> None: ...
    async def close(self) -> None: ...
    def transaction(self) -> AsyncContextManager[TransactionPort]: ...
    async def get_process(self, pid: int) -> ACB: ...
    async def list_processes(self) -> list[ACB]: ...
    async def get_messages(self, pid: int) -> list[dict]: ...
    async def get_events(self, pid: int, limit: int = 50) -> list[dict]: ...
    async def get_active_messages(self, pid: int) -> list[dict]: ...
    async def page_summaries(self, pid: int) -> list[dict]: ...
    async def archive_page(self, pid: int, messages: list[dict], summary: str) -> Event: ...
    async def process_counts(self, pid: int) -> dict: ...
