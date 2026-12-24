import asyncio
import gc
import json
import sqlite3
import sys
import weakref
from pathlib import Path

import pytest

from mini_agent_os.config import KernelConfig
from mini_agent_os.drivers.llm import BaseLLMDriver, LLMResponse, MockLLMDriver
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.acb import ACB, InvalidStateTransitionError, ProcessStatus as S, SyscallRequest
from mini_agent_os.kernel.core import Kernel


def response(name="sys_noop", tokens=10, **args):
    return LLMResponse(request=SyscallRequest(syscall=name, args=args), tokens_used=tokens)


THREE_STEPS = [response(), response(), response("sys_exit", result="finished")]
HUMAN_STEPS = [response(), response("sys_ask_human", question="Continue?"), response("sys_exit", result="approved result")]


@pytest.fixture
async def make_kernel(tmp_path):
    kernels = []

    async def create(driver=None, filename="kernel.db", config=None):
        kernel = Kernel(SQLiteStorage(tmp_path / filename), driver or MockLLMDriver(), config)
        kernels.append(kernel)
        await kernel.boot()
        return kernel

    yield create
    for kernel in reversed(kernels):
        await kernel.close()


async def test_round_robin_and_priority(make_kernel):
    """WO01 acceptance 1: equal-priority rotation, plus priority ordering."""
    driver = MockLLMDriver(default_script=THREE_STEPS, delay=0.001)
    kernel = await make_kernel(driver)
    first = await kernel.submit("first")
    second = await kernel.submit("second")
    snapshots = []
    for _ in range(6):
        await kernel.step_once()
        snapshots.append([p.step_count for p in await kernel.storage.list_processes()])
    assert snapshots == [[1, 0], [1, 1], [2, 1], [2, 2], [3, 2], [3, 3]]
    assert driver.calls == [first, second, first, second, first, second]
    assert all(p.status == S.TERMINATED for p in await kernel.storage.list_processes())

    low = await kernel.submit("low priority", priority=9)
    high = await kernel.submit("high priority", priority=1)
    assert (await kernel.step_once()).pid == high
    assert (await kernel.storage.get_process(low)).step_count == 0
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(low)).status == S.TERMINATED


async def test_quota_and_max_steps_do_not_block_peers(make_kernel):
    """WO01 acceptance 2: infinite scripts are stopped without harming peers."""
    driver = MockLLMDriver(default_script=[response(tokens=100)], repeat_last=True)
    kernel = await make_kernel(driver)
    quota_pid = await kernel.submit("quota loop", token_budget=150)
    steps_pid = await kernel.submit("step loop", max_steps=2)
    normal_pid = await kernel.submit("normal")
    driver.scripts[normal_pid] = THREE_STEPS
    await kernel.run_until_idle()
    quota, steps, normal = await kernel.storage.list_processes()
    assert quota.pid == quota_pid and quota.status == S.KILLED
    assert quota.error_reason == "QUOTA_EXCEEDED" and quota.token_used == 200 and quota.step_count == 2
    assert steps.pid == steps_pid and steps.status == S.KILLED
    assert steps.error_reason == "MAX_STEPS_EXCEEDED" and steps.step_count == 2
    assert normal.status == S.TERMINATED and normal.result == "finished"


async def test_destroy_and_recreate_kernel_preserves_human_wait(tmp_path):
    """WO01 acceptance 3: destroy kernel AND driver, resume from one SQLite file."""
    path = tmp_path / "reboot.db"
    kernel = Kernel(SQLiteStorage(path), MockLLMDriver(default_script=HUMAN_STEPS))
    await kernel.boot()
    pid = await kernel.submit("needs approval")
    await kernel.run_until_idle()
    before = await kernel.storage.get_process(pid)
    assert before.status == S.WAITING_HUMAN and before.step_count == 2
    assert json.loads(before.pending_syscall_json)["syscall"] == "sys_ask_human"
    await kernel.close()
    reference = weakref.ref(kernel)
    del kernel
    gc.collect()
    assert reference() is None

    kernel = Kernel(SQLiteStorage(path), MockLLMDriver(default_script=HUMAN_STEPS))
    try:
        await kernel.boot()
        assert await kernel.storage.get_process(pid) == before
        assert await kernel.step_once() is None
        await kernel.resume_human(pid, "approved")
        await kernel.run_until_idle()
        after = await kernel.storage.get_process(pid)
        assert after.status == S.TERMINATED and after.step_count == 3 and after.token_used == 30
        assert after.pending_syscall_json is None and after.result == "approved result"
        history = await kernel.storage.get_messages(pid)
        assert [m["content"] for m in history if m["content"] == "approved"] == ["approved"]
        assert len([m for m in history if m["role"] == "assistant"]) == 3
    finally:
        await kernel.close()


async def test_terminal_state_safety(make_kernel):
    """WO01 acceptance 4: terminal processes can never be resumed."""
    kernel = await make_kernel()
    normal = await kernel.submit("finish")
    killed = await kernel.submit("no budget", token_budget=0)
    await kernel.run_until_idle()
    for pid, expected in [(normal, S.TERMINATED), (killed, S.KILLED)]:
        acb = await kernel.storage.get_process(pid)
        assert acb.status == expected
        with pytest.raises(InvalidStateTransitionError):
            await kernel.resume_human(pid, "approved")
        for status in S:
            with pytest.raises(InvalidStateTransitionError):
                acb.transition(status)
        assert await kernel.storage.get_process(pid) == acb


@pytest.mark.parametrize("status", [S.READY, S.RUNNING, S.WAITING_IO])
async def test_boot_recovers_runnable_and_interrupted_states(make_kernel, status):
    kernel = await make_kernel()
    pid = await kernel.submit("interrupted")
    acb = await kernel.storage.get_process(pid)
    if status != S.READY:
        acb = acb.transition(S.RUNNING)
        if status == S.WAITING_IO:
            acb = acb.transition(S.WAITING_IO)
        await kernel.storage.checkpoint(acb)
    await kernel.close()
    restarted = await make_kernel()
    assert (await restarted.storage.get_process(pid)).status == S.READY
    await restarted.boot()  # idempotent; must not enqueue the PID twice
    await restarted.run_until_idle()
    assert (await restarted.storage.get_process(pid)).step_count == 1


@pytest.mark.parametrize("limits,reason", [
    ({"token_budget": 0}, "QUOTA_EXCEEDED"), ({"max_steps": 0}, "MAX_STEPS_EXCEEDED"),
])
async def test_preflight_limits_never_call_model(make_kernel, limits, reason):
    driver = MockLLMDriver()
    kernel = await make_kernel(driver)
    pid = await kernel.submit("blocked", **limits)
    await kernel.run_until_idle()
    acb = await kernel.storage.get_process(pid)
    assert acb.status == S.KILLED and acb.error_reason == reason and acb.step_count == 0
    assert driver.calls == []


async def test_exit_can_use_last_allowed_step(make_kernel):
    kernel = await make_kernel()
    pid = await kernel.submit("one step", max_steps=1)
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(pid)).status == S.TERMINATED


async def test_checkpoint_rolls_back_process_and_messages(make_kernel):
    kernel = await make_kernel()
    pid = await kernel.submit("atomic transaction")
    before = await kernel.storage.get_process(pid)
    with pytest.raises(sqlite3.IntegrityError):
        await kernel.storage.checkpoint(before.transition(S.RUNNING, step_count=1), [
            {"role": "assistant", "content": "would have been inserted"},
            {"role": "assistant", "content": "invalid", "token_est": -1},
        ])
    assert await kernel.storage.get_process(pid) == before
    assert len(await kernel.storage.get_messages(pid)) == 1


async def test_schema_wal_foreign_keys_and_fts_sync(make_kernel):
    kernel = await make_kernel()
    pid = await kernel.submit("schema")
    with sqlite3.connect(kernel.storage.path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"processes", "messages", "memory_pages", "memory_pages_fts", "ipc_messages"} <= tables
        conn.execute("INSERT INTO memory_pages(pid,summary,raw_content,created_at) VALUES(?,?,?,?)", (pid, "alpha", "details", "now"))
        assert conn.execute("SELECT count(*) FROM memory_pages_fts WHERE memory_pages_fts MATCH 'alpha'").fetchone()[0] == 1
        conn.execute("UPDATE memory_pages SET summary='beta'")
        assert conn.execute("SELECT count(*) FROM memory_pages_fts WHERE memory_pages_fts MATCH 'alpha'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM memory_pages_fts WHERE memory_pages_fts MATCH 'beta'").fetchone()[0] == 1
        conn.execute("DELETE FROM memory_pages")
        assert conn.execute("SELECT count(*) FROM memory_pages_fts WHERE memory_pages_fts MATCH 'beta'").fetchone()[0] == 0
    with pytest.raises(sqlite3.IntegrityError):
        await kernel.storage.create_process(ACB(pid=0, parent_pid=999, goal="invalid parent"))


async def test_unknown_syscall_returns_observation_then_continues(make_kernel):
    driver = MockLLMDriver(default_script=[response("invented_call"), response("sys_exit", result="recovered")])
    kernel = await make_kernel(driver)
    pid = await kernel.submit("handle bad output")
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(pid)).result == "recovered"
    assert any("UNKNOWN_SYSCALL_OR_INVALID_ARGS" in m["content"] for m in await kernel.storage.get_messages(pid))


@pytest.mark.parametrize("mode,reason", [("error", "LLM_ERROR:RuntimeError"), ("timeout", "LLM_TIMEOUT")])
async def test_driver_failure_is_local_to_pid(make_kernel, mode, reason):
    class UnreliableDriver(BaseLLMDriver):
        async def step(self, messages, available_syscalls):
            if json.loads(messages[0]["content"])["mini_agent_os"]["pid"] == 1:
                if mode == "timeout":
                    await asyncio.sleep(10)
                raise RuntimeError("simulated failure")
            return response("sys_exit", result="healthy")

    kernel = await make_kernel(UnreliableDriver(), config=KernelConfig(llm_timeout_seconds=0.05))
    failed = await kernel.submit("fail")
    healthy = await kernel.submit("succeed")
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(failed)).error_reason == reason
    assert (await kernel.storage.get_process(healthy)).status == S.TERMINATED


async def test_background_loop_wakes_on_submit_and_human_reply(make_kernel):
    kernel = await make_kernel(MockLLMDriver(default_script=HUMAN_STEPS))
    task = asyncio.create_task(kernel.run())

    async def wait_for_state(pid, status):
        async def poll():
            while (await kernel.storage.get_process(pid)).status != status:
                await asyncio.sleep(0.005)
        await asyncio.wait_for(poll(), timeout=3)

    try:
        await asyncio.sleep(0)  # let the loop enter idle before submitting
        pid = await kernel.submit("background")
        await wait_for_state(pid, S.WAITING_HUMAN)
        replies = await asyncio.gather(
            kernel.resume_human(pid, "approved"), kernel.resume_human(pid, "duplicate"), return_exceptions=True
        )
        assert sum(isinstance(r, InvalidStateTransitionError) for r in replies) == 1
        await wait_for_state(pid, S.TERMINATED)
    finally:
        kernel.stop()
        await asyncio.wait_for(task, timeout=3)


async def test_mock_global_sequence(make_kernel):
    driver = MockLLMDriver(sequence=[response(), response("sys_exit", result="second"), response("sys_exit", result="first")])
    kernel = await make_kernel(driver)
    first, second = await kernel.submit("first"), await kernel.submit("second")
    await kernel.run_until_idle()
    assert driver.calls == [first, second, first]
    assert (await kernel.storage.get_process(first)).result == "first"


@pytest.mark.parametrize("crash_state", ["human", "running"])
async def test_forced_os_process_termination_recovers(tmp_path, crash_state):
    """Kill a separate interpreter without close/cleanup, then open its WAL DB."""
    path = tmp_path / "hard-crash.db"
    worker = Path(__file__).with_name("crash_worker.py")
    child = await asyncio.create_subprocess_exec(
        sys.executable, str(worker), str(path), crash_state,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        line = await asyncio.wait_for(child.stdout.readline(), timeout=15)
        assert line.rstrip(b"\r\n") == b"CHECKPOINT_READY", line
    finally:
        if child.returncode is None:
            child.kill()
        await asyncio.wait_for(child.wait(), timeout=10)
    kernel = Kernel(SQLiteStorage(path), MockLLMDriver(default_script=HUMAN_STEPS))
    try:
        await kernel.boot()
        acb = await kernel.storage.get_process(1)
        if crash_state == "human":
            assert acb.status == S.WAITING_HUMAN and acb.step_count == 2
        else:
            assert acb.status == S.READY and acb.step_count == 0
            await kernel.run_until_idle()
        await kernel.resume_human(1, "approved")
        await kernel.run_until_idle()
        acb = await kernel.storage.get_process(1)
        assert acb.status == S.TERMINATED and acb.step_count == 3 and acb.token_used == 30
    finally:
        await kernel.close()
