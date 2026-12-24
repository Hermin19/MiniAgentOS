"""L0 synchronization requests. The kernel owns timer and condition evaluation."""
from pydantic import Field

from mini_agent_os.kernel.acb import ProcessStatus as S
from mini_agent_os.kernel.syscall import PermissionLevel, SyscallArgs, SyscallGateway, SyscallSpec
from mini_agent_os.kernel.waits import Wait


class WaitChild(SyscallArgs):
    child_pid: int | None = Field(default=None, gt=0, lt=2**63)
    timeout_sec: float = Field(default=60, gt=0, allow_inf_nan=False)


class WaitMessage(SyscallArgs):
    timeout_sec: float = Field(default=30, gt=0, allow_inf_nan=False)


class Sleep(SyscallArgs):
    seconds: float = Field(default=5, gt=0, le=300)


def register_sync(gateway: SyscallGateway) -> None:
    gateway.register(SyscallSpec("sys_wait_child", WaitChild, PermissionLevel.L0,
        lambda args: Wait(S.WAITING_CHILD, args.timeout_sec, args.child_pid), "sync",
        "Wait for a direct child to exit. Omit child_pid to wait for any active child.", requires=("ipc",)))
    gateway.register(SyscallSpec("sys_wait_msg", WaitMessage, PermissionLevel.L0,
        lambda args: Wait(S.WAITING_MSG, args.timeout_sec), "sync",
        "Block until mail arrives and consume up to 50 unread messages.", requires=("ipc",)))
    gateway.register(SyscallSpec("sys_sleep", Sleep, PermissionLevel.L0,
        lambda args: Wait(S.SLEEPING, args.seconds), "sync",
        "Sleep for up to 300 seconds without consuming inference steps."))
