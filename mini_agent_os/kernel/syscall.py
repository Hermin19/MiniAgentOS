"""Validated syscall registry and permission policy; no concrete tool imports."""
from dataclasses import dataclass
from enum import IntEnum
from typing import Awaitable, Callable, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from mini_agent_os.config import PermissionPolicy
from mini_agent_os.kernel.acb import SyscallRequest


class PermissionLevel(IntEnum):
    L0 = 0
    L1 = 1
    L2 = 2


class SyscallArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ExitArgs(SyscallArgs):
    result: str


class HumanArgs(SyscallArgs):
    question: str = ""


Handler = Callable[[int, BaseModel], Awaitable[dict]]
CallKind = Literal["observation", "exit", "human", "io"]


@dataclass(frozen=True)
class SyscallSpec:
    name: str
    args_model: type[BaseModel]
    level: PermissionLevel
    handler: Handler
    kind: CallKind = "io"
    description: str = ""


@dataclass(frozen=True)
class PreparedCall:
    spec: SyscallSpec
    args: BaseModel
    request: SyscallRequest


class SyscallValidationError(ValueError):
    pass


async def _noop(pid: int, args: BaseModel) -> dict:
    return {}


async def _values(pid: int, args: BaseModel) -> dict:
    return args.model_dump()


class SyscallGateway:
    def __init__(self, policy: PermissionPolicy | None = None) -> None:
        self.policy = policy or PermissionPolicy()
        self._registry: dict[str, SyscallSpec] = {}
        self.register(SyscallSpec("sys_noop", SyscallArgs, PermissionLevel.L0, _noop, "observation"))
        self.register(SyscallSpec("sys_exit", ExitArgs, PermissionLevel.L0, _values, "exit"))
        self.register(SyscallSpec("sys_ask_human", HumanArgs, PermissionLevel.L2, _values, "human"))

    def register(self, spec: SyscallSpec) -> None:
        if spec.name in self._registry:
            raise ValueError(f"Duplicate syscall: {spec.name}")
        self._registry[spec.name] = spec

    def available_syscalls(self) -> list[dict]:
        return [{"name": spec.name, "description": spec.description,
                 "parameters": spec.args_model.model_json_schema()}
                for spec in self._registry.values()]

    def prepare(self, request: SyscallRequest) -> PreparedCall:
        try:
            spec = self._registry[request.syscall]
            args = spec.args_model.model_validate(request.args)
        except (KeyError, ValidationError):
            # Do not echo invalid inputs: they can contain secrets or huge strings.
            raise SyscallValidationError("UNKNOWN_SYSCALL_OR_INVALID_ARGS") from None
        return PreparedCall(spec, args, request)

    def needs_approval(self, call: PreparedCall) -> bool:
        return call.spec.level == PermissionLevel.L2 or (
            call.spec.level == PermissionLevel.L1 and self.policy.require_l1_approval
        )

    async def execute(self, pid: int, call: PreparedCall, *, approved: bool = False) -> dict:
        if self.needs_approval(call) and not approved:
            raise PermissionError("Human approval required")
        try:
            output = await call.spec.handler(pid, call.args)
            return {"ok": True, "syscall": call.spec.name, **output}
        except PermissionError:
            return {"ok": False, "syscall": call.spec.name, "error": "Permission Denied"}
        except FileNotFoundError:
            return {"ok": False, "syscall": call.spec.name, "error": "File Not Found"}
        except Exception as exc:
            return {"ok": False, "syscall": call.spec.name, "error": f"TOOL_ERROR:{type(exc).__name__}"}
