"""Read-only path grants. Never accept an owner PID or source path from a reader."""
import asyncio
from typing import Literal

from pydantic import Field

from mini_agent_os.kernel.ports import Event, StoragePort
from mini_agent_os.kernel.syscall import CallContext, PermissionLevel, SyscallArgs, SyscallGateway, SyscallSpec
from mini_agent_os.syscalls.fs import FileSandbox, PathArgs, atomic_write


class ShareArgs(PathArgs):
    target_pid: int = Field(gt=0, lt=2**63)
    permission: Literal["read"] = "read"


class GrantArgs(SyscallArgs):
    grant_id: int = Field(gt=0, lt=2**63)


class ImportArgs(GrantArgs):
    dest_path: str = Field(min_length=1, max_length=4096)
    overwrite: bool = False


def register_file_share(gateway: SyscallGateway, files: FileSandbox, storage: StoragePort) -> None:
    async def share(ctx: CallContext, args: ShareArgs) -> dict:
        owner = ctx.caller.pid

        def relative_path() -> str:
            path = files.regular_file(owner, args.path)
            return path.relative_to(files.workspace(owner)).as_posix()

        # Only metadata validation runs here. The grant and caller observation
        # commit together; readers never hold a database lock while copying.
        try:
            relative = await asyncio.to_thread(relative_path)
        except FileNotFoundError:
            return {"ok": False, "error": "File Not Found"}
        except (IsADirectoryError, NotADirectoryError):
            return {"ok": False, "error": "INVALID_PATH_TYPE"}
        except (OSError, RuntimeError, ValueError):
            return {"ok": False, "error": "Permission Denied"}
        grant = await ctx.tx.grant_file(owner, args.target_pid, relative)
        if grant is None:
            return {"ok": False, "error": "INVALID_RECIPIENT"}
        ctx.events.append(Event("FILE_SHARED", f"grant_id={grant['grant_id']} target_pid={args.target_pid}"))
        return grant

    async def listing(ctx: CallContext, args: SyscallArgs) -> dict:
        return {"grants": await ctx.tx.list_file_grants(ctx.caller.pid)}

    async def access(pid: int, args: GrantArgs | ImportArgs) -> dict:
        grant = await storage.get_file_grant(pid, args.grant_id)
        if grant is None:
            raise PermissionError
        owner, relative = grant["owner_pid"], grant["rel_path"]
        if isinstance(args, ImportArgs):
            result = await asyncio.to_thread(copy_file, owner, relative, pid, args)
        else:
            result = await files.read(owner, PathArgs(path=relative))
        return {"grant_id": args.grant_id, "owner_pid": owner, **result}

    def copy_file(owner: int, relative: str, pid: int, args: ImportArgs) -> dict:
        source = files.regular_file(owner, relative)
        dest = files.resolve(pid, args.dest_path)
        if dest.exists() and not args.overwrite:
            raise FileExistsError
        if dest.exists() and not dest.is_file():
            raise IsADirectoryError
        with source.open("rb") as stream:
            data = stream.read(files.config.max_import_bytes + 1)
        if len(data) > files.config.max_import_bytes:
            return {"ok": False, "error": "FILE_TOO_LARGE"}
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest = files.resolve(pid, args.dest_path)
        atomic_write(dest, data, overwrite=args.overwrite)
        return {"dest_path": dest.relative_to(files.workspace(pid)).as_posix(), "bytes_copied": len(data)}

    def read_event(output: dict) -> Event:
        return Event("FILE_SHARE_READ", f"grant_id={output['grant_id']} owner_pid={output['owner_pid']}")

    def import_event(output: dict) -> Event:
        return Event("FILE_IMPORTED", f"grant_id={output['grant_id']} bytes_copied={output['bytes_copied']}")

    gateway.register(SyscallSpec("sys_share_file", ShareArgs, PermissionLevel.L1, share,
                                 "database", "Grant another PID read access to one of your files.",
                                 requires=("file_share", "fs_read")))
    gateway.register(SyscallSpec("sys_list_shared_files", SyscallArgs, PermissionLevel.L0, listing,
                                 "database", "List grants received from other processes.", requires=("file_share",)))
    gateway.register(SyscallSpec("sys_read_shared_file", GrantArgs, PermissionLevel.L0, access,
                                 description="Read a bounded UTF-8 preview of a granted file.", audit=read_event,
                                 requires=("file_share", "fs_read")))
    gateway.register(SyscallSpec("sys_import_shared_file", ImportArgs, PermissionLevel.L1, access,
                                 description="Copy granted bytes to your workspace without returning file contents.",
                                 audit=import_event, requires=("file_share", "fs_write")))
