from pydantic import Field, model_validator

from mini_agent_os.kernel.memory import search_terms
from mini_agent_os.kernel.ports import Event
from mini_agent_os.kernel.syscall import CallContext, PermissionLevel, SyscallArgs, SyscallGateway, SyscallSpec


class RecallArgs(SyscallArgs):
    query: str | None = Field(default=None, max_length=1024)
    page_id: int | None = Field(default=None, gt=0, lt=2**63)
    limit: int = Field(default=3, gt=0, lt=2**63)

    @model_validator(mode="after")
    def require_selector(self) -> "RecallArgs":
        if self.page_id is None and not (self.query or "").strip():
            raise ValueError("Provide a query or page_id")
        return self


async def recall(ctx: CallContext, args: RecallArgs) -> dict:
    pages = await ctx.tx.recall(ctx.caller.pid, args.page_id, search_terms(args.query or ""), args.limit)
    ctx.events.append(Event("MEMORY_PAGE_IN", f"hits={len(pages)}"))
    return {"pages": pages}


def register_memory(gateway: SyscallGateway) -> None:
    gateway.register(SyscallSpec("sys_recall_memory", RecallArgs, PermissionLevel.L0, recall, "database",
                                 "Recall your own pages by page_id or keyword query."))
