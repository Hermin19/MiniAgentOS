import asyncio
import json
import os
import signal
import sqlite3
import sys
from io import StringIO

import pytest
from rich.console import Console

from mini_agent_os.config import SandboxConfig
from mini_agent_os.drivers.llm import LLMResponse, MockLLMDriver
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.acb import InvalidStateTransitionError, ProcessStatus as S, SyscallRequest
from mini_agent_os.kernel.core import Kernel
from mini_agent_os.kernel.syscall import PermissionLevel, SyscallArgs, SyscallGateway, SyscallSpec
from mini_agent_os.shell.cli import interact, live_top
from mini_agent_os.shell.commands import ShellController, split_commands
from mini_agent_os.shell.render import notification
from mini_agent_os.syscalls.exec_py import PythonSandbox
from mini_agent_os.syscalls.fs import FileSandbox


def request(name, **args):
    return LLMResponse(request=SyscallRequest(syscall=name, args=args), tokens_used=10)


EXIT = request("sys_exit", result="finished")
ASK = request("sys_ask_human", question="Choose a name?")
EXEC = request("sys_exec_py", code="print('[red]literal[/red]')\nprint('last line')")


@pytest.fixture
async def launch(tmp_path):
    kernels = []

    async def start(script=None, driver=None):
        gateway = SyscallGateway()
        files = FileSandbox(SandboxConfig(workspace_root=tmp_path / "workspaces"))
        files.register(gateway)
        PythonSandbox(files).register(gateway)
        kernel = Kernel(SQLiteStorage(tmp_path / "shell.db"),
                        driver or MockLLMDriver(default_script=script or [EXIT]), gateway=gateway)
        kernels.append(kernel)
        await kernel.boot()
        return kernel, ShellController(kernel)

    yield start
    for kernel in kernels:
        await kernel.close()


async def test_headless_shell_round_trip(launch):
    kernel, shell = await launch([EXEC, request("sys_delete_file", path="keep.txt"), ASK, EXIT])
    run = shell.execute
    assert "PID 1" in await run('submit "test [red] 测试" --priority 2 --budget 321 --max-steps 7')
    acb = await kernel.storage.get_process(1)
    assert (acb.goal, acb.priority, acb.token_budget, acb.max_steps) == ("test [red] 测试", 2, 321, 7)
    await kernel.run_until_idle()
    listing = await run("ps --active")
    assert all(v in listing for v in ("WAITING_HUMAN", "sys_exec_py", "1/7", "10/321", "test [red] 测试"))
    assert "1 active" in await run("top")
    details = await run("show 1")
    assert all(v in details for v in ("pending_syscall_json", "[red]literal[/red]", "last line", "token_used"))
    assert "Error" in await run("reply 1 wrong")
    assert "approved" in await run("approve 1")
    await kernel.run_until_idle()
    assert "sys_delete_file" in await run("show 1")
    assert "rejected" in await run('reject 1 "keep my file"')
    await kernel.run_until_idle()
    assert "Choose a name?" in await run("show 1")
    assert "Error" in await run("approve 1")
    assert "reply delivered" in await run('reply 1 "Mini Agent"')
    await kernel.run_until_idle()
    assert "finished" in await run("show 1")
    assert "TERMINATED" in await run("ps")
    assert "TERMINATED" not in await run("ps --active")
    history = await kernel.storage.get_messages(1)
    assert any("keep my file" in m["content"] for m in history)
    assert any(m["content"] == "Mini Agent" for m in history)
    logs = await run("logs 1 --tail 100")
    assert all(name in logs for name in ("REJECTED", "HUMAN_REQUIRED", "HUMAN_REPLY", "EXIT"))
    assert "keep my file" not in logs and "Mini Agent" not in logs
    assert "20 events" in await run("logs 1")
    assert "approve PID" in await run("help")
    assert "Stopping" in await run("quit") and shell.exiting


@pytest.mark.parametrize("command", [
    "missing", "submit", "submit ''", "submit bad --budget -5", 'submit "oops', "show abc",
    "logs 1 --tail 0", "ps --bad", "reply 3", "kill", "logs 999", "show 999", "kill 999",
    "approve 999", "reject 999", "reply 999 text", "exit extra",
])
async def test_invalid_input_keeps_shell_usable(launch, command):
    _, shell = await launch()
    assert (await shell.execute(command)).startswith("Error")
    assert not shell.exiting and "submit" in await shell.execute("help")


async def test_kill_ready_waiting_and_terminal(launch):
    driver = MockLLMDriver(scripts={2: [ASK], 3: [EXIT]})
    kernel, shell = await launch(driver=driver)
    ready, waiting, peer = [await kernel.submit(str(i)) for i in range(3)]
    assert "KILLED" in await shell.execute(f"kill {ready}")
    await kernel.run_until_idle()
    assert driver.calls == [waiting, peer]
    assert (await kernel.storage.get_process(waiting)).status == S.WAITING_HUMAN
    await kernel.kill(waiting, "STOP_WAIT")
    for pid, reason in [(ready, "USER_KILLED"), (waiting, "STOP_WAIT")]:
        acb = await kernel.storage.get_process(pid)
        assert acb.status == S.KILLED and acb.error_reason == reason and acb.pending_syscall_json is None
        assert (await kernel.storage.get_events(pid))[-1]["event_type"] == "KILLED"
    assert (await kernel.storage.get_process(peer)).status == S.TERMINATED
    for pid in (ready, waiting, peer):
        with pytest.raises(InvalidStateTransitionError):
            await kernel.kill(pid)
    assert "Error" in await shell.execute("kill 1")


async def test_kill_running_inference_does_not_cancel_scheduler(launch):
    entered, cancelled, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Slow(MockLLMDriver):
        async def step(self, messages, available_syscalls):
            if not entered.is_set():
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return EXIT

    kernel, _ = await launch(driver=Slow())
    kernel.on_event(lambda e: finished.set() if e["event_type"] == "EXIT" else None)
    victim = await kernel.submit("slow")
    peer = await kernel.submit("healthy")
    runner = asyncio.create_task(kernel.run())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert (await kernel.storage.get_process(victim)).status == S.RUNNING
        await asyncio.wait_for(kernel.kill(victim), 3)
        await asyncio.wait_for(finished.wait(), 3)
        assert cancelled.is_set() and not runner.done()
        assert (await kernel.storage.get_process(victim)).status == S.KILLED
        assert (await kernel.storage.get_process(peer)).status == S.TERMINATED
    finally:
        kernel.stop()
        await asyncio.wait_for(runner, 3)


async def test_kill_approved_python_from_prompt(launch, tmp_path):
    code = ("from pathlib import Path\nimport time\nPath('started').touch()\n"
            "time.sleep(1.4)\nPath('survived').touch()\ntime.sleep(20)")
    driver = MockLLMDriver(scripts={1: [request("sys_exec_py", code=code, timeout_sec=25)], 2: [EXIT]})
    kernel, shell = await launch(driver=driver)
    pid = await kernel.submit("long tool")
    await kernel.run_until_idle()
    root = tmp_path / "workspaces" / "pid_1"
    assert "approved" in await asyncio.wait_for(shell.execute("approve 1"), 2)

    async def started():
        while not (root / "started").exists():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(started(), 3)
    assert (await kernel.storage.get_process(pid)).status == S.WAITING_IO
    peer = await kernel.submit("another")
    assert "KILLED" in await asyncio.wait_for(shell.execute("kill 1"), 3)
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(peer)).status == S.TERMINATED
    await asyncio.sleep(1.5)
    assert not (root / "survived").exists()
    killed = await kernel.storage.get_process(pid)
    assert killed.status == S.KILLED and killed.pending_syscall_json is None
    assert (await kernel.storage.get_events(pid))[-1]["event_type"] == "KILLED"


async def test_late_result_cannot_revive_killed_pid(launch):
    entered = asyncio.Event()

    async def late(pid, args):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return {"data": "late"}

    kernel, _ = await launch([request("late"), EXIT])
    kernel.gateway.register(SyscallSpec("late", SyscallArgs, PermissionLevel.L0, late))
    pid = await kernel.submit("cancel")
    await kernel.step_once()
    await asyncio.wait_for(entered.wait(), 3)
    await kernel.kill(pid)
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(pid)).status == S.KILLED
    assert "SYSCALL_RESULT" not in [e["event_type"] for e in await kernel.storage.get_events(pid)]
    assert await kernel.step_once() is None


async def test_event_history_survives_reboots_and_tail_is_chronological(launch):
    kernel, shell = await launch([EXEC, EXIT])
    pid = await kernel.submit("persistent")
    await kernel.run_until_idle()
    await kernel.close()
    kernel, shell = await launch([EXEC, EXIT])
    await shell.execute("approve 1")
    await kernel.run_until_idle()
    events = await kernel.storage.get_events(pid)
    kinds = [e["event_type"] for e in events]
    order = ["SUBMIT", "INFERENCE", "SYSCALL_REQUEST", "APPROVAL_REQUIRED", "APPROVED",
             "SYSCALL_RESULT", "EXIT"]
    assert [kinds.index(k) for k in order] == sorted(kinds.index(k) for k in order)
    assert json.loads(events[kinds.index("SYSCALL_RESULT")]["detail_json"])["exit_code"] == 0
    logs = await shell.execute("logs 1")
    assert "last line" not in logs
    assert logs.index("SUBMIT") < logs.index("APPROVAL_REQUIRED") < logs.index("APPROVED") < logs.index("EXIT")
    await kernel.close()
    restarted, shell = await launch()
    assert await shell.execute("logs 1") == logs
    assert await restarted.storage.get_events(pid, 2) == events[-2:]
    tail = await shell.execute("logs 1 --tail 2")
    assert "SUBMIT" not in tail and tail.index("SYSCALL_RESULT") < tail.index("EXIT")


async def test_callbacks_and_single_line_notifications(launch):
    kernel, _ = await launch([EXEC, ASK, EXIT])
    sync, async_events = [], []
    done = asyncio.Event()

    async def observe(event):
        async_events.append(event)
        if event["event_type"] == "EXIT":
            done.set()

    remove = kernel.on_event(sync.append)
    kernel.on_event(observe)
    pid = await kernel.submit("events")
    await kernel.run_until_idle()
    await kernel.reject_syscall(pid)
    await kernel.run_until_idle()
    await kernel.resume_human(pid, "answer")
    await kernel.run_until_idle()
    await asyncio.wait_for(done.wait(), 2)
    assert sync == async_events
    notices = [e for e in sync if notification(e)]
    assert [(e["pid"], e["event_type"], e["status"]) for e in notices] == [
        (pid, "APPROVAL_REQUIRED", "WAITING_HUMAN"),
        (pid, "HUMAN_REQUIRED", "WAITING_HUMAN"),
        (pid, "EXIT", "TERMINATED"),
    ]
    assert "sys_exec_py" in notification(notices[0])
    assert "reply" in notification(notices[1])
    remove()
    await kernel.kill(await kernel.submit("other"))
    assert sync[-1]["event_type"] == "EXIT"


async def test_failed_event_insert_rolls_back_kill_and_sends_no_notification(launch):
    kernel, _ = await launch()
    pid = await kernel.submit("atomic")
    received = []
    kernel.on_event(received.append)
    conn = sqlite3.connect(kernel.storage.path)
    try:
        conn.execute("""CREATE TRIGGER fail_kill BEFORE INSERT ON kernel_events
                        WHEN NEW.event_type='KILLED' BEGIN SELECT RAISE(ABORT, 'blocked'); END""")
    finally:
        conn.close()
    with pytest.raises(sqlite3.IntegrityError):
        await kernel.kill(pid)
    assert not received and (await kernel.storage.get_process(pid)).status == S.READY
    assert len(await kernel.storage.get_events(pid)) == 1
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(pid)).status == S.TERMINATED


@pytest.mark.parametrize("term", ["xterm", "dumb"])
async def test_top_refresh_and_ctrl_c_leave_kernel_running(launch, monkeypatch, term):
    kernel, shell = await launch()
    monkeypatch.setenv("TERM", term)
    buf = StringIO()
    console = Console(file=buf, force_terminal=True, color_system=None, width=105)
    original = signal.getsignal(signal.SIGINT)
    runner = asyncio.create_task(kernel.run())
    view = asyncio.create_task(live_top(shell, console))

    async def displayed(text):
        while text not in buf.getvalue():
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(displayed("0 active"), 2)
        await kernel.submit("while viewing")
        await asyncio.wait_for(displayed("TERMINATED"), 3)
        handler = signal.getsignal(signal.SIGINT)
        assert handler != original
        handler(signal.SIGINT, None)
        await asyncio.wait_for(view, 2)
        assert signal.getsignal(signal.SIGINT) == original and not runner.done()
        assert "PID 2" in await shell.execute("submit after")
    finally:
        kernel.stop()
        view.cancel()
        await asyncio.gather(view, return_exceptions=True)
        await runner


async def test_module_entrypoint_with_redirected_input(tmp_path):
    db = tmp_path / "mock.db"
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "mini_agent_os.shell", "--mock", "--db", str(db),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={k: v for k, v in os.environ.items() if not k.startswith("LLM_")},
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(b'submit "offline"\nps\ntop\nexit\n'), 10)
        assert proc.returncode == 0, err
        assert b"Submitted PID 1" in out and b"offline" in out and b"Stopping" in out
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    db.rename(tmp_path / "closed.db")


async def test_multiline_paste_preserves_approval_and_reply_prompts(launch, monkeypatch):
    kernel, _ = await launch([EXEC, ASK, EXIT])
    output = StringIO()
    prompts = []

    async def top(controller, console):
        await kernel.run_until_idle()
        console.print(await controller.snapshot())

    monkeypatch.setattr("mini_agent_os.shell.cli.live_top", top)

    class Session:
        async def prompt_async(self, prompt, *, default):
            prompts.append(default)
            if len(prompts) == 1:
                return 'submit "演示人工审批" --budget 5000\r\ntop\r\n'
            if len(prompts) == 2:
                assert "WAITING_HUMAN" in output.getvalue()
                return 'ps\nshow 1\napprove 1\nreply 1 "同意"\nlogs 1 --tail 50'
            if len(prompts) == 3:
                assert "Python source" in output.getvalue()
                assert (await kernel.storage.get_process(1)).status == S.WAITING_HUMAN
                return default
            if len(prompts) == 4:
                await kernel.run_until_idle()
                assert "Choose a name?" in (await kernel.storage.get_process(1)).pending_syscall_json
                return default
            await kernel.run_until_idle()
            return "exit"

    await interact(kernel, Console(file=output, width=120), Session())
    assert prompts == ["", "", "approve 1", 'reply 1 "同意"', ""]
    assert "Error" not in output.getvalue()
    assert "HUMAN_REPLY" in output.getvalue()
    assert (await kernel.storage.get_process(1)).status == S.TERMINATED


def test_paste_does_not_split_quoted_goals_or_run_unfinished_input():
    assert split_commands('submit "first\nkill 1\nlast"\n\nps') == ['submit "first\nkill 1\nlast"', "ps"]
    with pytest.raises(ValueError):
        split_commands('submit "unfinished\napprove 1')
