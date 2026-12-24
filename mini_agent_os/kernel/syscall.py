"""Validated syscall registry and permission policy; no concrete tool imports."""
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Awaitable, Callable, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from mini_agent_os.config import KernelConfig, PermissionPolicy
from mini_agent_os.kernel.acb import ACB, Capability, ProcessPermissions, SyscallRequest
from mini_agent_os.kernel.ports import Event, TransactionPort
from mini_agent_os.kernel.waits import Wait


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


@dataclass
class CallContext:
    """Kernel-owned identity and effects for a single SQLite transaction."""
    caller: ACB
    config: KernelConfig
    tx: TransactionPort
    events: list[Event] = field(default_factory=list)
    child: ACB | None = None
    child_events: tuple[Event, ...] = ()
    recipient: int | None = None
    now: float = 0


Handler = Callable[[int, BaseModel], Awaitable[dict]]
DatabaseHandler = Callable[[CallContext, BaseModel], Awaitable[dict]]
CallKind = Literal["observation", "exit", "human", "io", "database", "sync"]


@dataclass(frozen=True)
class SyscallSpec:
    name: str
    args_model: type[BaseModel]
    level: PermissionLevel
    handler: Handler | DatabaseHandler | Callable[[SyscallArgs], Wait]
    kind: CallKind = "io"
    description: str = ""
    audit: Callable[[dict], Event] | None = None
    requires: tuple[Capability, ...] = ()
    authorize_args: Callable[[ProcessPermissions, BaseModel], str | None] | None = None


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

    def available_syscalls(self, permissions: ProcessPermissions | None = None) -> list[dict]:
        return [{"name": spec.name, "description": spec.description,
                 "parameters": spec.args_model.model_json_schema()}
                for spec in self._registry.values()
                if permissions is None or not self.missing_permissions(permissions, spec)]

    @staticmethod
    def missing_permissions(permissions: ProcessPermissions, spec: SyscallSpec) -> tuple[str, ...]:
        return tuple(name for name in spec.requires if not getattr(permissions, name))

    def permission_error(self, permissions: ProcessPermissions, call: PreparedCall) -> dict | None:
        missing = self.missing_permissions(permissions, call.spec)
        if missing:
            return {"error": "PERMISSION_DENIED", "missing": missing}
        error = call.spec.authorize_args(permissions, call.args) if call.spec.authorize_args else None
        return {"error": error} if error else None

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

    def wait_spec(self, call: PreparedCall) -> Wait:
        if call.spec.kind != "sync" or self.needs_approval(call):
            raise PermissionError("Invalid wait request")
        return call.spec.handler(call.args)

    async def execute(self, pid: int, call: PreparedCall, *, approved: bool = False,
                      context: CallContext | None = None) -> dict:
        if self.needs_approval(call) and not approved:
            raise PermissionError("Human approval required")
        if call.spec.kind == "database":
            if context is None or context.caller.pid != pid:
                raise PermissionError("Missing caller transaction")
            # Let database errors abort the whole transaction, including read receipts.
            output = await call.spec.handler(context, call.args)
            return {"ok": True, "syscall": call.spec.name, **output}
        try:
            output = await call.spec.handler(pid, call.args)
            return {"ok": True, "syscall": call.spec.name, **output}
        except PermissionError:
            return {"ok": False, "syscall": call.spec.name, "error": "Permission Denied"}
        except FileNotFoundError:
            return {"ok": False, "syscall": call.spec.name, "error": "File Not Found"}
        except FileExistsError:
            return {"ok": False, "syscall": call.spec.name, "error": "FILE_EXISTS"}
        except (IsADirectoryError, NotADirectoryError):
            return {"ok": False, "syscall": call.spec.name, "error": "INVALID_PATH_TYPE"}
        except Exception as exc:
            return {"ok": False, "syscall": call.spec.name, "error": f"TOOL_ERROR:{type(exc).__name__}"}
