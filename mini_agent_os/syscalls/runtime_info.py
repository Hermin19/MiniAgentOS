"""L0 observations from a single caller checkpoint and the kernel's clock."""
from datetime import datetime, timezone

from mini_agent_os.kernel.syscall import CallContext, PermissionLevel, SyscallArgs, SyscallGateway, SyscallSpec


async def get_time(ctx: CallContext, args: SyscallArgs) -> dict:
    return {"utc_iso": datetime.fromtimestamp(ctx.now, timezone.utc).isoformat(), "unix_timestamp": ctx.now}


async def get_process_info(ctx: CallContext, args: SyscallArgs) -> dict:
    p = ctx.caller
    root = await ctx.tx.get_process(p.root_pid)
    remaining = await ctx.tx.tree_remaining(root.pid)
    counts = await ctx.tx.process_counts(p.pid)
    return {
        "pid": p.pid, "parent_pid": p.parent_pid, "root_pid": root.pid, "priority": p.priority,
        "step_count": p.step_count, "max_steps": p.max_steps, "steps_remaining": p.max_steps - p.step_count,
        "token_used": p.token_used, "token_budget": p.token_budget,
        "tree_token_used": root.token_budget - remaining, "tree_token_budget": root.token_budget,
        "tree_token_remaining": max(0, remaining), "shared_tree_budget": ctx.config.scheduler.shared_tree_budget,
        "memory_pages_count": counts["memory_pages"], "unread_ipc_count": counts["unread_ipc"],
        "permissions": p.permissions.model_dump(),
    }


def register_runtime_info(gateway: SyscallGateway) -> None:
    gateway.register(SyscallSpec("sys_get_time", SyscallArgs, PermissionLevel.L0, get_time,
                                 "database", "Current UTC time and Unix timestamp."))
    gateway.register(SyscallSpec("sys_get_process_info", SyscallArgs, PermissionLevel.L0, get_process_info,
                                 "database", "Inspect your process, steps, token budgets, memory and mailbox."))
