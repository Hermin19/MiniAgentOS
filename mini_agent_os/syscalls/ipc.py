"""Process tree and mailbox calls. Identity comes from the kernel, never the model."""
import json

from pydantic import Field, field_validator

from mini_agent_os.kernel.acb import ACB, Capability, ProcessPermissions
from mini_agent_os.kernel.ports import Event
from mini_agent_os.kernel.syscall import CallContext, PermissionLevel, SyscallArgs, SyscallGateway, SyscallSpec


class SpawnArgs(SyscallArgs):
    goal: str = Field(min_length=1)
    priority: int | None = Field(default=None, ge=0, lt=2**63)
    token_budget: int | None = Field(default=None, ge=1, lt=2**63)
    max_steps: int | None = Field(default=None, ge=1, lt=2**63)
    permissions: dict[Capability, bool] | None = None


class SendArgs(SyscallArgs):
    to_pid: int = Field(gt=0, lt=2**63)
    payload: str

    @field_validator("payload")
    @classmethod
    def validate_size(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 8192:
            raise ValueError("IPC payload exceeds 8 KiB")
        return value


class ReadArgs(SyscallArgs):
    limit: int = Field(default=10, ge=1, le=50)


def spawn_permission_error(permissions: ProcessPermissions, args: SpawnArgs) -> str | None:
    try:
        permissions.for_child(args.permissions)
    except PermissionError:
        return "PRIVILEGE_ESCALATION_DENIED"
    return None


async def spawn(ctx: CallContext, args: SpawnArgs) -> dict:
    parent, config = ctx.caller, ctx.config
    permissions = parent.permissions.for_child(args.permissions)
    depth, count = await ctx.tx.spawn_limits(parent.pid)
    policy = config.ipc
    if depth >= policy.max_spawn_depth:
        return {"ok": False, "error": "Permission Denied", "reason": "MAX_SPAWN_DEPTH"}
    if count >= policy.max_children_per_parent:
        return {"ok": False, "error": "Permission Denied", "reason": "MAX_CHILDREN_PER_PARENT"}
    remaining = max(1, parent.token_budget - parent.token_used)
    if config.scheduler.shared_tree_budget:
        remaining = min(remaining, await ctx.tx.tree_remaining(parent.root_pid))
        if remaining <= 0:
            return {"ok": False, "error": "QUOTA_EXCEEDED"}
    requested = args.token_budget or policy.default_child_budget or config.default_token_budget
    child = ACB(pid=0, parent_pid=parent.pid, goal=args.goal, ready_since=ctx.now,
                permissions=permissions,
                priority=parent.priority if args.priority is None else args.priority,
                token_budget=min(requested, remaining), max_steps=args.max_steps or config.default_max_steps)
    ctx.child_events = (Event("SUBMIT", f"parent_pid={parent.pid}"),)
    ctx.child = await ctx.tx.create_process(child, events=ctx.child_events)
    result = {"child_pid": ctx.child.pid, "status": ctx.child.status.value}
    ctx.events.append(Event("SPAWN", f"child_pid={ctx.child.pid} budget={child.token_budget}", json.dumps(result)))
    return result


async def list_children(ctx: CallContext, args: SyscallArgs) -> dict:
    return {"children": await ctx.tx.list_children(ctx.caller.pid)}


async def send_msg(ctx: CallContext, args: SendArgs) -> dict:
    message_id = await ctx.tx.send_msg(ctx.caller.pid, args.to_pid, args.payload)
    if message_id is None:
        return {"ok": False, "error": "INVALID_RECIPIENT", "to_pid": args.to_pid}
    ctx.recipient = args.to_pid
    ctx.events.append(Event("IPC_SEND", f"to_pid={args.to_pid} message_id={message_id}"))
    return {"message_id": message_id}


async def read_msg(ctx: CallContext, args: ReadArgs) -> dict:
    messages = await ctx.tx.read_msg(ctx.caller.pid, args.limit)
    ctx.events.append(Event("IPC_READ", f"count={len(messages)}"))
    return {"messages": messages}


def register_ipc(gateway: SyscallGateway) -> None:
    for name, model, level, handler, description in (
        ("sys_spawn", SpawnArgs, PermissionLevel.L1, spawn, "Start a direct child with an independent goal."),
        ("sys_list_children", SyscallArgs, PermissionLevel.L0, list_children, "List direct children and results."),
        ("sys_send_msg", SendArgs, PermissionLevel.L1, send_msg, "Send up to 8192 UTF-8 bytes to another PID."),
        ("sys_read_msg", ReadArgs, PermissionLevel.L0, read_msg, "Consume the oldest unread messages in your inbox."),
    ):
        spawning = name == "sys_spawn"
        gateway.register(SyscallSpec(name, model, level, handler, "database", description,
                                     requires=("spawn",) if spawning else ("ipc",),
                                     authorize_args=spawn_permission_error if spawning else None))
