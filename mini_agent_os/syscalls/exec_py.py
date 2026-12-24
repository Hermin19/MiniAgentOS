"""Approved Python subprocess execution, with bounded output and lifetime.

This is not a container: approved code still has the host user's OS permissions.
"""
import asyncio
import codecs
import os
import subprocess
import sys

from pydantic import Field

from mini_agent_os.kernel.syscall import PermissionLevel, SyscallArgs, SyscallGateway, SyscallSpec
from mini_agent_os.syscalls.fs import FileSandbox


class ExecArgs(SyscallArgs):
    code: str = Field(min_length=1, max_length=100000)
    timeout_sec: int = Field(default=10, ge=1, le=30)


def minimal_environment() -> dict[str, str]:
    # No API keys, PYTHONPATH, user site configuration, or arbitrary host vars.
    allowed = {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP"}
    env = {name: value for name, value in os.environ.items() if name.upper() in allowed}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


async def terminate_tree(proc: asyncio.subprocess.Process) -> None:
    if os.name == "nt":
        executable = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe")
        try:
            killer = await asyncio.create_subprocess_exec(
                executable, "/F", "/T", "/PID", str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(killer.wait(), timeout=5)
            except asyncio.TimeoutError:
                killer.kill()
                await killer.wait()
        except OSError:
            pass
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.wait()


async def collect_output(stream: asyncio.StreamReader, limit: int, output: list[str]) -> None:
    """Drain continuously, retaining only the prefix (communicate() is unbounded)."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    retained = 0
    while True:
        chunk = await stream.read(8192)
        text = decoder.decode(chunk, final=not chunk)
        if retained < limit:
            part = text[:limit - retained]
            output.append(part)
            retained += len(part)
        if not chunk:
            break


class PythonSandbox:
    def __init__(self, files: FileSandbox) -> None:
        self.files = files

    async def execute(self, pid: int, args: ExecArgs) -> dict:
        root = await asyncio.to_thread(self.files.workspace, pid)
        # If kill arrives during process creation, obtain the handle first so
        # the same tree cleanup runs even in the narrow startup window.
        launch = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-I", "-X", "utf8", "-u", "-c", args.code,
            # Ctrl+C from the shell (including top) must not interrupt the tool.
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            start_new_session=os.name != "nt",
            cwd=str(root), env=minimal_environment(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        ))
        try:
            proc = await asyncio.shield(launch)
        except asyncio.CancelledError:
            proc = await launch
            await terminate_tree(proc)
            raise
        stdout: list[str] = []
        stderr: list[str] = []
        readers = [asyncio.create_task(collect_output(proc.stdout, self.files.config.max_output_chars, stdout)),
                   asyncio.create_task(collect_output(proc.stderr, self.files.config.max_output_chars, stderr))]
        timed_out = False

        async def finish() -> None:
            await proc.wait()
            await asyncio.gather(*readers)

        completion = asyncio.create_task(finish())
        try:
            await asyncio.wait_for(asyncio.shield(completion), timeout=args.timeout_sec)
        except asyncio.TimeoutError:
            timed_out = True
            await terminate_tree(proc)
        except asyncio.CancelledError:
            await terminate_tree(proc)
            raise
        finally:
            # A descendant may keep an inherited pipe open. Cleanup is bounded.
            try:
                await asyncio.wait_for(asyncio.shield(completion), timeout=0.5)
            except asyncio.TimeoutError:
                completion.cancel()
                for reader in readers:
                    reader.cancel()
            await asyncio.gather(completion, *readers, return_exceptions=True)
        return {"exit_code": proc.returncode, "timed_out": timed_out,
                "stdout": "".join(stdout), "stderr": "".join(stderr)}

    def register(self, gateway: SyscallGateway) -> None:
        gateway.register(SyscallSpec("sys_exec_py", ExecArgs, PermissionLevel.L2, self.execute))
