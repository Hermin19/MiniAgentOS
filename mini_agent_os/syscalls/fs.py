import asyncio
from pathlib import Path, PureWindowsPath

from pydantic import Field

from mini_agent_os.config import SandboxConfig
from mini_agent_os.kernel.syscall import PermissionLevel, SyscallArgs, SyscallGateway, SyscallSpec


class PathArgs(SyscallArgs):
    path: str = Field(min_length=1, max_length=4096)


class ListArgs(PathArgs):
    path: str = "."


class WriteArgs(PathArgs):
    content: str


class FileSandbox:
    """Path-constrained file tools; not an OS security boundary for Python code."""

    def __init__(self, config: SandboxConfig | None = None) -> None:
        self.config = config or SandboxConfig()
        self.base = self.config.workspace_root.resolve()

    def workspace(self, pid: int) -> Path:
        if type(pid) is not int or pid <= 0:
            raise PermissionError("Permission Denied")
        root = self.base / f"pid_{pid}"
        # Reject a substituted PID directory, including Windows junctions.
        if root.is_symlink() or root.resolve() != root:
            raise PermissionError("Permission Denied")
        root.mkdir(parents=True, exist_ok=True)
        return root

    def resolve(self, pid: int, path: str) -> Path:
        windows = PureWindowsPath(path)
        parts = path.replace("\\", "/").split("/")
        if (not path or "\x00" in path or windows.drive or windows.root
                or Path(path).is_absolute() or ".." in parts):
            raise PermissionError("Permission Denied")
        for part in parts:
            if part in {"", "."}:
                continue
            if (":" in part or part.endswith((" ", "."))
                    or PureWindowsPath(part).is_reserved()
                    or any(char in part for char in '<>"|?*')):
                raise PermissionError("Permission Denied")
        root = self.workspace(pid)
        resolved = root.joinpath(*parts).resolve()
        if not resolved.is_relative_to(root):
            raise PermissionError("Permission Denied")
        return resolved

    async def read(self, pid: int, args: PathArgs) -> dict:
        def operation() -> dict:
            path = self.resolve(pid, args.path)
            if path.exists() and not path.is_file():
                raise ValueError("Expected a regular file")
            with path.open("rb") as file:
                data = file.read(self.config.max_read_bytes + 1)
            return {"content": data[:self.config.max_read_bytes].decode("utf-8", errors="replace"),
                    "truncated": len(data) > self.config.max_read_bytes}
        return await asyncio.to_thread(operation)

    async def write(self, pid: int, args: WriteArgs) -> dict:
        def operation() -> dict:
            path = self.resolve(pid, args.path)
            data = args.content.encode("utf-8")
            if len(data) > self.config.max_write_bytes:
                raise ValueError("Write size exceeds sandbox limit")
            path.parent.mkdir(parents=True, exist_ok=True)
            path = self.resolve(pid, args.path)
            if path.exists() and not path.is_file():
                raise ValueError("Expected a regular file")
            path.write_bytes(data)
            return {"bytes_written": len(data)}
        return await asyncio.to_thread(operation)

    async def delete(self, pid: int, args: PathArgs) -> dict:
        def operation() -> dict:
            self.resolve(pid, args.path).unlink()
            return {"deleted": True}
        return await asyncio.to_thread(operation)

    async def list_dir(self, pid: int, args: ListArgs) -> dict:
        def operation() -> dict:
            entries = []
            for entry in self.resolve(pid, args.path).iterdir():
                if len(entries) == self.config.max_dir_entries:
                    return {"entries": sorted(entries), "truncated": True}
                entries.append(entry.name)
            return {"entries": sorted(entries), "truncated": False}
        return await asyncio.to_thread(operation)

    def register(self, gateway: SyscallGateway) -> None:
        for name, model, level, handler in [
            ("sys_read_file", PathArgs, PermissionLevel.L0, self.read),
            ("sys_list_dir", ListArgs, PermissionLevel.L0, self.list_dir),
            ("sys_write_file", WriteArgs, PermissionLevel.L1, self.write),
            ("sys_delete_file", PathArgs, PermissionLevel.L2, self.delete),
        ]:
            gateway.register(SyscallSpec(name, model, level, handler))
