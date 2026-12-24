import asyncio
import heapq
import os
import re
import tempfile
from collections.abc import Iterator
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath

from pydantic import Field

from mini_agent_os.config import SandboxConfig
from mini_agent_os.kernel.syscall import PermissionLevel, SyscallArgs, SyscallGateway, SyscallSpec
from mini_agent_os.syscalls._patch import PatchError, apply_diff


class PathArgs(SyscallArgs):
    path: str = Field(min_length=1, max_length=4096)


class ListArgs(PathArgs):
    path: str = "."


class WriteArgs(PathArgs):
    content: str


class MkdirArgs(PathArgs):
    parents: bool = True


class SearchArgs(ListArgs):
    pattern: str = Field(default="*", min_length=1, max_length=4096)
    max_results: int = Field(default=100, ge=1, le=200)


class GrepArgs(ListArgs):
    pattern: str = Field(min_length=1, max_length=4096)
    is_regex: bool = False
    case_sensitive: bool = True
    max_matches: int = Field(default=50, ge=1, le=200)


class EditArgs(PathArgs):
    old_text: str = Field(min_length=1)
    new_text: str
    replace_all: bool = False


class PatchArgs(PathArgs):
    patch: str = Field(min_length=1)


def atomic_write(path: Path, data: bytes, *, overwrite: bool = True) -> None:
    """Publish a complete sibling file, avoiding check-then-replace for exclusive imports."""
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
        if overwrite:
            if path.is_file():
                temporary.chmod(path.stat().st_mode)
            temporary.replace(path)
        elif os.name == "nt":
            temporary.rename(path)  # Windows rename refuses an existing destination.
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def matches_glob(path: Path, pattern: list[str]) -> bool:
    """Match basenames recursively, or path components with ** spanning zero or more."""
    if len(pattern) == 1:
        return fnmatchcase(path.name, pattern[0])
    parts = path.parts
    positions = {0}
    for part in pattern:
        if not positions:
            return False
        if part == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {i + 1 for i in positions if i < len(parts) and fnmatchcase(parts[i], part)}
    return len(parts) in positions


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

    @staticmethod
    def _parts(path: str, *, glob: bool = False) -> list[str]:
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
                    or any(char in part for char in ('<>"|' if glob else '<>"|?*'))):
                raise PermissionError("Permission Denied")
        return parts

    def resolve(self, pid: int, path: str) -> Path:
        parts = self._parts(path)
        root = self.workspace(pid)
        resolved = root.joinpath(*parts).resolve()
        if not resolved.is_relative_to(root):
            raise PermissionError("Permission Denied")
        return resolved

    def regular_file(self, pid: int, path: str) -> Path:
        source = self.resolve(pid, path)
        if not source.exists():
            raise FileNotFoundError
        if not source.is_file():
            raise IsADirectoryError
        return source

    async def read(self, pid: int, args: PathArgs) -> dict:
        def operation() -> dict:
            path = self.regular_file(pid, args.path)
            with path.open("rb") as file:
                data = file.read(self.config.max_read_bytes + 1)
            return {"content": data[:self.config.max_read_bytes].decode("utf-8", errors="replace"),
                    "truncated": len(data) > self.config.max_read_bytes}
        return await asyncio.to_thread(operation)

    def _walk(self, pid: int, start: Path) -> Iterator[Path]:
        """Revalidate each entry before traversal. Skip aliases to avoid junction cycles."""
        root = self.workspace(pid)
        stack = [start]
        while stack:
            path = stack.pop()
            if path != start:
                try:
                    if path.is_symlink() or self.resolve(pid, path.relative_to(root).as_posix()) != path:
                        continue
                except (OSError, RuntimeError):
                    continue
                yield path
            if path.is_dir():
                stack.extend(sorted(path.iterdir(), reverse=True))

    async def mkdir(self, pid: int, args: MkdirArgs) -> dict:
        def operation() -> dict:
            path = self.resolve(pid, args.path)
            path.mkdir(parents=args.parents, exist_ok=True)
            return {"path": path.relative_to(self.workspace(pid)).as_posix()}
        return await asyncio.to_thread(operation)

    async def search(self, pid: int, args: SearchArgs) -> dict:
        def operation() -> dict:
            start = self.resolve(pid, args.path)
            if not start.exists():
                raise FileNotFoundError
            if not start.is_dir():
                raise NotADirectoryError
            pattern = [s for s in self._parts(args.pattern, glob=True) if s not in {"", "."}]
            if not pattern:
                return {"ok": False, "error": "INVALID_GLOB"}
            root = self.workspace(pid)
            hits = (item.relative_to(root).as_posix() for item in self._walk(pid, start)
                    if matches_glob(item.relative_to(start), pattern))
            paths = heapq.nsmallest(args.max_results + 1, hits)
            return {"paths": paths[:args.max_results], "truncated": len(paths) > args.max_results}
        return await asyncio.to_thread(operation)

    async def grep(self, pid: int, args: GrepArgs) -> dict:
        def operation() -> dict:
            start = self.resolve(pid, args.path)
            if not start.exists():
                raise FileNotFoundError
            try:
                pattern = re.compile(args.pattern if args.is_regex else re.escape(args.pattern),
                                     0 if args.case_sensitive else re.IGNORECASE)
            except (re.error, OverflowError, RecursionError):
                return {"ok": False, "error": "INVALID_REGEX"}
            root = self.workspace(pid)
            matches = []
            files = self._walk(pid, start) if start.is_dir() else [start]
            for item in files:
                if not item.is_file() or item.stat().st_size > self.config.max_grep_bytes:
                    continue
                with item.open("rb") as stream:
                    data = stream.read(self.config.max_grep_bytes + 1)
                if b"\x00" in data or len(data) > self.config.max_grep_bytes:
                    continue
                for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
                    if pattern.search(line):
                        if len(matches) == args.max_matches:
                            return {"matches": matches, "truncated": True}
                        matches.append({"path": item.relative_to(root).as_posix(),
                                        "line_number": number, "line": line[:300]})
            return {"matches": matches, "truncated": False}
        return await asyncio.to_thread(operation)

    async def edit(self, pid: int, args: EditArgs | PatchArgs) -> dict:
        def operation() -> dict:
            path = self.regular_file(pid, args.path)
            limit = self.config.max_write_bytes
            with path.open("rb") as source:
                data = source.read(limit + 1)
            if len(data) > limit:
                return {"ok": False, "error": "FILE_TOO_LARGE"}
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                return {"ok": False, "error": "INVALID_UTF8"}
            if isinstance(args, EditArgs):
                count = text.count(args.old_text)
                if not count:
                    return {"ok": False, "error": "MATCH_NOT_FOUND"}
                if count > 1 and not args.replace_all:
                    return {"ok": False, "error": "AMBIGUOUS_MATCH", "match_count": count}
                growth = len(args.new_text.encode()) - len(args.old_text.encode())
                if len(data) + count * growth > limit:
                    return {"ok": False, "error": "FILE_TOO_LARGE"}
                updated = text.replace(args.old_text, args.new_text)
                result = {"replacements": count}
            else:
                try:
                    updated, count = apply_diff(text, args.patch)
                except PatchError as exc:
                    return {"ok": False, "error": str(exc)}
                result = {"hunks": count}
            encoded = updated.encode("utf-8")
            if len(encoded) > limit:
                return {"ok": False, "error": "FILE_TOO_LARGE"}
            atomic_write(self.regular_file(pid, args.path), encoded)
            return {**result, "bytes_written": len(encoded)}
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
            ("sys_mkdir", MkdirArgs, PermissionLevel.L1, self.mkdir),
            ("sys_search_file", SearchArgs, PermissionLevel.L0, self.search),
            ("sys_grep", GrepArgs, PermissionLevel.L0, self.grep),
            ("sys_edit_file", EditArgs, PermissionLevel.L1, self.edit),
            ("sys_apply_patch", PatchArgs, PermissionLevel.L1, self.edit),
        ]:
            gateway.register(SyscallSpec(name, model, level, handler,
                                         requires=("fs_read",) if level == PermissionLevel.L0 else ("fs_write",)))
