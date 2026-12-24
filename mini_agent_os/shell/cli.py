"""Async terminal and composition root for MiniAgentOS."""
import argparse
import asyncio
import shlex
import signal
import sys
from collections import deque
from contextlib import nullcontext
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.application import create_app_session
from prompt_toolkit.output.plain_text import PlainTextOutput
from prompt_toolkit.patch_stdout import patch_stdout
from rich.console import Console
from rich.live import Live

from mini_agent_os.config import KernelConfig, MemoryConfig, SandboxConfig
from mini_agent_os.demo_live import live_config
from mini_agent_os.drivers.llm import LLMResponse, MockLLMDriver, TeamDemoDriver
from mini_agent_os.drivers.openai_llm import OpenAICompatibleDriver
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.acb import SyscallRequest
from mini_agent_os.kernel.core import Kernel
from mini_agent_os.kernel.syscall import SyscallGateway
from mini_agent_os.shell import render
from mini_agent_os.shell.commands import ShellController, split_commands
from mini_agent_os.syscalls.exec_py import PythonSandbox
from mini_agent_os.syscalls.fs import FileSandbox
from mini_agent_os.syscalls.ipc import register_ipc
from mini_agent_os.syscalls.memory import register_memory


def mock_driver() -> MockLLMDriver:
    def call(name: str, **args: str) -> LLMResponse:
        return LLMResponse(request=SyscallRequest(syscall=name, args=args), tokens_used=100)

    return MockLLMDriver(default_script=[
        call("sys_noop"),
        call("sys_exec_py", code="print('Hello from MiniAgentOS')"),
        call("sys_ask_human", question="What should we call this demo?"),
        call("sys_exit", result="Mock demo complete"),
    ], delay=0.5)


async def live_top(controller: ShellController, console: Console) -> None:
    # Windows ProactorEventLoop has no add_signal_handler. Restore the prompt's
    # SIGINT behavior even on a failed refresh or cancelled session.
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    previous = signal.signal(signal.SIGINT, lambda *_: loop.call_soon_threadsafe(stop.set))
    try:
        panel = Live(console=console, auto_refresh=False, transient=True,
                     redirect_stdout=False, redirect_stderr=False)
        previous_frame = None
        with panel if console.is_interactive else nullcontext() as live:
            while not stop.is_set():
                view = await controller.snapshot()
                if live is not None:
                    live.update(view, refresh=True)
                else:
                    # TERM=dumb has no cursor movement. Print only changed frames.
                    with console.capture() as capture:
                        console.print(view)
                    frame = capture.get()
                    if frame != previous_frame:
                        console.file.write(frame)
                        console.file.flush()
                        previous_frame = frame
                try:
                    await asyncio.wait_for(stop.wait(), 0.5)
                except asyncio.TimeoutError:
                    pass
    finally:
        signal.signal(signal.SIGINT, previous)


async def read_pipe() -> str:
    line = await asyncio.to_thread(sys.stdin.readline)
    if not line:
        raise EOFError
    return line


async def interact(kernel: Kernel, console: Console, session: PromptSession | None) -> None:
    controller = ShellController(kernel)
    deferred: list[str] = []

    def notify(event: dict) -> None:
        line = render.notification(event)
        if line:
            if controller.top_requested and session is not None:
                deferred.append(line)
            else:
                print(line, flush=True)

    unsubscribe = kernel.on_event(notify)
    pending: deque[str] = deque()
    try:
        while not controller.exiting:
            try:
                if not session:
                    line = await read_pipe()
                elif pending and shlex.split(pending[0])[0] in {"ps", "show", "logs", "top", "help"}:
                    line = pending.popleft()
                else:
                    # Pasted follow-up actions stay editable. In particular, let
                    # the operator inspect show output before approving a tool.
                    default = pending.popleft() if pending else ""
                    if default and shlex.split(default)[0] == "reply":
                        console.print("Wait for 'waiting for your reply' before pressing Enter.")
                    text = await session.prompt_async("agent-os> ", default=default)
                    if default and text != default:
                        pending.clear()
                    lines = split_commands(text)
                    if not lines:
                        continue
                    line = lines[0]
                    pending.extendleft(reversed(lines[1:]))
            except KeyboardInterrupt:
                pending.clear()
                continue
            except ValueError as exc:
                pending.clear()
                console.print(f"Error - {exc}", style="red", markup=False)
                continue
            except EOFError:
                break
            if not line.strip():
                continue
            output = await controller.handle(line)
            if controller.top_requested and session is not None:
                try:
                    await live_top(controller, console)
                finally:
                    controller.top_requested = False
                    for notice in deferred:
                        print(notice, flush=True)
                    deferred.clear()
            else:
                console.print(output)
            if controller.failed and pending:
                pending.clear()
                console.print("Skipped remaining pasted commands.", style="yellow")
    finally:
        unsubscribe()
        kernel.stop()


async def run_shell(kernel: Kernel, console: Console, session: PromptSession | None) -> None:
    try:
        await kernel.boot()
        paused = [p.pid for p in await kernel.storage.list_processes() if p.status.value == "WAITING_HUMAN"]
        if paused:
            console.print("Waiting for input on PID " + ", ".join(map(str, paused)) + "  |  show PID")
        # A redirected Windows stdout has no Win32 console buffer.
        output = create_app_session(output=PlainTextOutput(sys.stdout)) if session is None else nullcontext()
        with output, patch_stdout(raw=True):
            foreground = asyncio.create_task(interact(kernel, console, session))
            background = asyncio.create_task(kernel.run())
            try:
                await asyncio.wait([foreground, background], return_when=asyncio.FIRST_COMPLETED)
                if foreground.done():
                    await foreground
            finally:
                kernel.stop()
                if not foreground.done():
                    foreground.cancel()
                await asyncio.gather(foreground, return_exceptions=True)
                await background
    finally:
        await kernel.close()


async def start(args: argparse.Namespace) -> None:
    # Keep a direct console for foreground frames. Only notifications go
    # through prompt_toolkit's stdout proxy while the user is editing a line.
    console = Console(file=sys.stdout)
    session = PromptSession() if sys.stdin.isatty() and sys.stdout.isatty() else None
    config = None if args.mock else live_config(args.env_file)
    gateway = SyscallGateway()
    files = FileSandbox(SandboxConfig(workspace_root=args.workspace))
    files.register(gateway)
    PythonSandbox(files).register(gateway)
    register_ipc(gateway)
    register_memory(gateway)
    if config:
        driver, mode = OpenAICompatibleDriver(config), config.model
    elif args.team:
        driver, mode = TeamDemoDriver(), "mock team"
    else:
        driver, mode = mock_driver(), "mock"
    try:
        memory = MemoryConfig(page_out_threshold_tokens=200) if args.team else MemoryConfig()
        settings = KernelConfig(database_path=args.db, memory=memory,
                                llm_timeout_seconds=config.timeout_sec + 5 if config else 30)
        kernel = Kernel(SQLiteStorage(args.db), driver, settings, gateway=gateway)
        console.print(f"MiniAgentOS   |   {mode}   |   {args.db}   |   help for commands",
                      style="bold cyan", markup=False)
        await run_shell(kernel, console, session)
    finally:
        if isinstance(driver, OpenAICompatibleDriver):
            await driver.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="MiniAgentOS management shell")
    parser.add_argument("--db", type=Path, default=Path("mini_agent_os.db"))
    parser.add_argument("--workspace", type=Path, default=Path("workspaces"))
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--mock", action="store_true", help="Run the offline four-step script")
    parser.add_argument("--team", action="store_true", help="Use --mock with two workers and 200-token paging")
    source.add_argument("--env-file", type=Path, help="Load live model settings from a local file")
    args = parser.parse_args()
    if args.team and not args.mock:
        parser.error("--team requires --mock")
    try:
        asyncio.run(start(args))
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as exc:
        parser.error(f"{type(exc).__name__} - check database path, workspace and model settings")
