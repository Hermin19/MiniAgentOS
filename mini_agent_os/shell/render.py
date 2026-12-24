"""Rich views shared by the interactive console and headless command tests."""
import json

from rich import box
from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from mini_agent_os.kernel.acb import ACB, ProcessStatus as S

COLORS = {
    S.READY: "cyan", S.RUNNING: "bold green", S.WAITING_IO: "blue",
    S.WAITING_HUMAN: "bold yellow", S.TERMINATED: "green", S.KILLED: "bold red",
    S.PAUSED: "yellow", S.SLEEPING: "bright_blue", S.WAITING_CHILD: "magenta", S.WAITING_MSG: "bright_cyan",
}
HELP = """MiniAgentOS   |   commands
  submit "goal" [--priority N] [--budget N] [--max-steps N] [--deny CAPABILITY]
  ps [--active]          List processes
  top                    Live status, Ctrl+C to return
  show PID               Full process and pending request
  approve PID            Start the pending tool
  reject PID [reason]    Refuse the pending tool
  reply PID "text"       Answer a human question
  kill PID               Stop a process
  pause PID              Pause now or after the current step
  resume PID             Requeue a paused process
  kill-tree PID          Stop a process and its active descendants
  logs PID [--tail N]    Latest events in time order (default 20)
  help                   Show commands
  exit / quit            Stop the kernel and close the database"""


def clean(value: str) -> str:
    # Display terminal control codes literally, including in model-supplied text.
    return "".join(c if c.isprintable() or c == "\n" else ascii(c)[1:-1] for c in value)


def processes(rows: list[ACB], *, active: bool = False, top: bool = False) -> Table:
    live = [p for p in rows if p.status not in (S.KILLED, S.TERMINATED)]
    title = f"MiniAgentOS   {len(live)} active / {len(rows)} total"
    if top:
        title += "   Ctrl+C to return"
    table = Table(title=title, title_justify="left", title_style="bold cyan",
                  box=box.SIMPLE, header_style="bold", padding=(0, 1), expand=True)
    for label in ("PID", "PPID", "Status", "Prio", "Steps", "Tokens/Budget", "Pending"):
        table.add_column(label, no_wrap=True)
    table.add_column("Goal", ratio=1, overflow="ellipsis", no_wrap=True, min_width=4)
    for p in live if active else rows:
        pending = json.loads(p.pending_syscall_json)["syscall"] if p.pending_syscall_json else "-"
        status = p.status.value + ("*" if p.pause_requested else "")
        table.add_row(str(p.pid), str(p.parent_pid or "-"), Text(status, COLORS[p.status]), str(p.priority),
                      f"{p.step_count}/{p.max_steps}", f"{p.token_used}/{p.token_budget}",
                      Text(clean(pending)), Text(clean(p.goal).replace("\n", " ")))
    return table


def details(p: ACB, *, memory_pages: int = 0, unread_ipc: int = 0, received_grants: int = 0) -> Group:
    fields = Table.grid(padding=(0, 2))
    fields.add_column(style="cyan")
    fields.add_column(overflow="fold")
    for key, value in p.model_dump(mode="json").items():
        if key != "pending_syscall_json":
            fields.add_row(key, Text("-" if value is None else clean(str(value)),
                                     style=COLORS[p.status] if key == "status" else ""))
    fields.add_row("memory_pages", str(memory_pages))
    fields.add_row("unread_ipc", str(unread_ipc))
    fields.add_row("received_grants", str(received_grants))
    if not p.pending_syscall_json:
        return Group(fields)
    payload = json.loads(p.pending_syscall_json)
    body = Text(json.dumps(payload, ensure_ascii=False, indent=2), overflow="fold")
    if payload["syscall"] == "sys_exec_py":
        body.append("\n\nPython source\n", style="bold yellow")
        body.append(clean(payload["args"]["code"]))
    return Group(fields, Panel(body, title="pending_syscall_json", border_style="yellow"))


def timeline(pid: int, events: list[dict]) -> Table:
    table = Table(title=f"PID {pid}   |   {len(events)} events", title_justify="left",
                  box=box.SIMPLE, expand=True)
    table.add_column("Time (UTC)", no_wrap=True)
    table.add_column("Event", style="cyan")
    table.add_column("Summary", ratio=1, overflow="fold")
    for event in events:
        kind = event["event_type"]
        style = {"EXIT": "green", "ERROR": "red", "KILLED": "red", "REJECTED": "yellow",
                 "APPROVAL_REQUIRED": "yellow", "HUMAN_REQUIRED": "yellow"}.get(kind, "")
        table.add_row(event["created_at"][:19].replace("T", " "), Text(kind, style),
                      Text(clean(event["summary"]).replace("\n", " ")))
    return table


def notification(event: dict) -> str | None:
    pid = event["pid"]
    kind = event["event_type"]
    summary = clean(event["summary"]).replace("\n", " ")
    if kind == "APPROVAL_REQUIRED":
        text = f"waiting for approval ({summary})"
    elif kind == "HUMAN_REQUIRED":
        text = "waiting for your reply"
    elif kind == "EXIT":
        text = "TERMINATED"
    elif kind == "KILLED":
        text = f"KILLED ({summary[:70]})"
    else:
        return None
    return f"[EVENT] PID {pid} {text}  |  show {pid}"
