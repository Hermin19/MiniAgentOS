"""Approved Python subprocess execution, with bounded output and lifetime.

This is not a container: approved code still has the host user's OS permissions.
"""
import asyncio
import codecs
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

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
    def __init__(self, files: FileSandbox, *, create_process=None) -> None:
        self.files = files
        self.create_process = create_process or asyncio.create_subprocess_exec

    async def execute(self, pid: int, args: ExecArgs) -> dict:
        root = await asyncio.to_thread(self.files.workspace, pid)
        if self.files.config.exec_backend == "docker":
            return await self._docker(root, args)
        return await self._subprocess(root, args)

    async def _subprocess(self, root: Path, args: ExecArgs) -> dict:
        # If kill arrives during process creation, obtain the handle first so
        # the same tree cleanup runs even in the narrow startup window.
        launch = asyncio.create_task(self.create_process(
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

    async def _docker(self, root: Path, args: ExecArgs) -> dict:
        config = self.files.config
        name = "miniagentos-" + uuid4().hex
        volume = str(root)
        # Docker interprets colon-delimited bind options. The host drive
        # prefix on Windows is the only colon allowed in the source.
        if ":" in str(root.relative_to(root.anchor)):
            return {"ok": False, "error": "INVALID_WORKSPACE_MOUNT"}
        command = (
            "docker", "run", "--rm", "--name", name, "--pull", "never",
            "--network", config.docker_network, "--memory", config.docker_memory_limit,
            "--cpus", config.docker_cpus, "--pids-limit", str(config.docker_pids_limit),
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "-v", f"{volume}:/workspace", "-w", "/workspace", "-i",
            config.docker_image, "python", "-I", "-X", "utf8", "-u", "-",
        )
        launch = asyncio.create_task(self.create_process(
            *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            start_new_session=os.name != "nt",
        ))
        try:
            proc = await asyncio.shield(launch)
        except asyncio.CancelledError:
            await self._cancel_docker_launch(launch, name)
            raise
        except OSError:
            return {"ok": False, "error": "SANDBOX_BACKEND_UNAVAILABLE"}

        stdout: list[str] = []
        stderr: list[str] = []

        async def feed() -> None:
            try:
                proc.stdin.write(args.code.encode("utf-8"))
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()

        tasks = [
            asyncio.create_task(feed()),
            asyncio.create_task(collect_output(proc.stdout, config.max_output_chars, stdout)),
            asyncio.create_task(collect_output(proc.stderr, config.max_output_chars, stderr)),
            asyncio.create_task(proc.wait()),
        ]
        timed_out = False
        try:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=args.timeout_sec)
        except asyncio.TimeoutError:
            timed_out = True
            await self._cleanup_docker(proc, name)
        except BaseException:
            await self._cleanup_docker(proc, name)
            raise
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if not timed_out and proc.returncode == 125:
            return {"ok": False, "error": "SANDBOX_BACKEND_UNAVAILABLE"}
        return {"exit_code": proc.returncode, "timed_out": timed_out,
                "stdout": "".join(stdout), "stderr": "".join(stderr)}

    async def _cancel_docker_launch(self, launch: asyncio.Task, name: str) -> None:
        try:
            proc = await launch
        except OSError:
            return
        await self._cleanup_docker(proc, name)

    async def _cleanup_docker(self, proc, name: str) -> None:
        # Stop the CLI before cleanup so it cannot submit a new start request.
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            cleanup = await self.create_process("docker", "rm", "-f", name,
                                                stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(cleanup.wait(), timeout=5)
            except asyncio.TimeoutError:
                cleanup.kill()
                await cleanup.wait()
        except OSError:
            pass
        # Drain pipes while reaping a stopped CLI to avoid a blocked wait.
        try:
            await asyncio.wait_for(asyncio.gather(proc.stdout.read(), proc.stderr.read(), proc.wait()), timeout=1)
        except asyncio.TimeoutError:
            pass

    def register(self, gateway: SyscallGateway) -> None:
        gateway.register(SyscallSpec("sys_exec_py", ExecArgs, PermissionLevel.L2, self.execute,
                                     requires=("exec_python",)))
