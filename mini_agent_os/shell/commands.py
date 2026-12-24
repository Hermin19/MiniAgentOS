"""Parse and execute one command with no dependency on terminal input."""
import argparse
import shlex
from io import StringIO

from rich.console import Console, RenderableType
from rich.text import Text

from mini_agent_os.kernel.acb import ProcessPermissions
from mini_agent_os.kernel.core import Kernel
from mini_agent_os.shell import render


def split_commands(text: str) -> list[str]:
    """Split pasted lines before shlex consumes newlines, preserving quoted text."""
    lines = []
    pending = ""
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        pending += line
        try:
            words = shlex.split(pending)
        except ValueError:
            # A quoted goal or reply may continue on the next line.
            pending += "\n"
            continue
        if words:
            lines.append(pending)
        pending = ""
    if pending:
        raise ValueError("Incomplete quote or escape in input")
    return lines


class Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs):
        super().__init__(add_help=False, allow_abbrev=False, **kwargs)

    def error(self, message: str) -> None:
        raise ValueError(f"{self.prog} - {message}")


def number(value: str) -> int:
    result = int(value)
    if not 0 <= result < 2**63:
        raise argparse.ArgumentTypeError("expected a non-negative SQLite integer")
    return result


def positive(value: str) -> int:
    result = number(value)
    if result == 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return result


def command_parser() -> Parser:
    parser = Parser(prog="agent-os")
    commands = parser.add_subparsers(dest="command", required=True)
    submit = commands.add_parser("submit")
    submit.add_argument("goal", nargs="+")
    submit.add_argument("--priority", type=number)
    submit.add_argument("--budget", type=number)
    submit.add_argument("--max-steps", type=number)
    submit.add_argument("--deny", choices=tuple(ProcessPermissions.model_fields), action="append", default=[])
    commands.add_parser("ps").add_argument("--active", action="store_true")
    for name in ("show", "approve", "reject", "reply", "kill", "pause", "resume", "kill-tree", "logs"):
        cmd = commands.add_parser(name)
        cmd.add_argument("pid", type=positive)
        if name == "logs":
            cmd.add_argument("--tail", type=positive, default=20)
        if name in ("reject", "reply"):
            cmd.add_argument("text", nargs="+" if name == "reply" else "*")
    for name in ("top", "help", "exit", "quit"):
        commands.add_parser(name)
    return parser


class ShellController:
    def __init__(self, kernel: Kernel):
        self.kernel = kernel
        self.parser = command_parser()
        self.exiting = False
        self.top_requested = False
        self.failed = False

    async def snapshot(self) -> RenderableType:
        return render.processes(await self.kernel.storage.list_processes(), top=True)

    async def handle(self, line: str) -> RenderableType:
        self.top_requested = False
        self.failed = False
        try:
            words = shlex.split(line)
            if not words:
                return Text()
            args = self.parser.parse_args(words)
            return await self._dispatch(args)
        except (ValueError, KeyError, OverflowError) as exc:
            self.failed = True
            return Text(f"Error - {render.clean(str(exc))}", style="red")

    async def execute(self, line: str, *, width: int = 120) -> str:
        """Return a plain text rendering. Headless top yields a single frame."""
        output = StringIO()
        Console(file=output, width=width, color_system=None).print(await self.handle(line))
        return output.getvalue().rstrip()

    async def _dispatch(self, args: argparse.Namespace) -> RenderableType:
        cmd = args.command
        kernel = self.kernel
        if cmd == "help":
            return Text(render.HELP)
        if cmd in ("exit", "quit"):
            self.exiting = True
            kernel.stop()
            return Text("Stopping MiniAgentOS")
        if cmd == "submit":
            goal = " ".join(args.goal)
            if not goal.strip():
                raise ValueError("submit requires a goal")
            pid = await kernel.submit(goal, priority=args.priority, token_budget=args.budget,
                                      max_steps=args.max_steps, permissions=dict.fromkeys(args.deny, False))
            return Text(f"Submitted PID {pid}", style="green")
        if cmd == "ps":
            return render.processes(await kernel.storage.list_processes(), active=args.active)
        if cmd == "top":
            self.top_requested = True
            return await self.snapshot()

        pid = args.pid
        if cmd == "show":
            acb = await kernel.storage.get_process(pid)
            return render.details(acb, **await kernel.storage.process_counts(pid))
        if cmd == "logs":
            await kernel.storage.get_process(pid)
            return render.timeline(pid, await kernel.storage.get_events(pid, limit=args.tail))
        if cmd == "approve":
            await kernel.approve_syscall(pid, wait=False)
            return Text(f"PID {pid} approved, running in background")
        if cmd == "reject":
            await kernel.reject_syscall(pid, " ".join(args.text))
            return Text(f"PID {pid} rejected")
        if cmd == "reply":
            text = " ".join(args.text)
            if not text.strip():
                raise ValueError("reply requires text")
            await kernel.resume_human(pid, text)
            return Text(f"PID {pid} reply delivered")
        if cmd == "kill":
            await kernel.kill(pid)
            return Text(f"PID {pid} KILLED", style="bold red")
        if cmd == "pause":
            process = await kernel.pause(pid)
            state = "pause requested" if process.pause_requested else "PAUSED"
            return Text(f"PID {pid} {state}", style="yellow")
        if cmd == "resume":
            await kernel.resume(pid)
            return Text(f"PID {pid} READY", style="cyan")
        if cmd == "kill-tree":
            victims = await kernel.kill_tree(pid)
            return Text(f"KILLED subtree PIDs {', '.join(map(str, victims))}", style="bold red")
        raise ValueError("Unknown command")
