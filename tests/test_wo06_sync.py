"""Deterministic process control, wait and scheduling acceptance for WO06."""
import asyncio
import json
import sqlite3
import time
from contextlib import closing

import httpx
import pytest

from mini_agent_os.config import KernelConfig, SchedulerConfig
from mini_agent_os.drivers.llm import LLMResponse, MockLLMDriver
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.acb import InvalidStateTransitionError, ProcessStatus as S, SyscallRequest
from mini_agent_os.kernel.core import Kernel
from mini_agent_os.kernel.syscall import PermissionLevel, SyscallArgs, SyscallGateway, SyscallSpec
from mini_agent_os.shell.commands import ShellController
from mini_agent_os.syscalls.ipc import register_ipc
from mini_agent_os.syscalls.sync import register_sync
from mini_agent_os.web.app import create_app


def call(name, tokens=10, **args):
    return LLMResponse(request=SyscallRequest(syscall=name, args=args), tokens_used=tokens)


EXIT = call("sys_exit", result="done")
NOOP = call("sys_noop")
ASK = call("sys_ask_human", question="Continue?")
SPAWN = call("sys_spawn", goal="worker")
WAIT = call("sys_wait_msg")
SLEEP = call("sys_sleep", seconds=1)
ANY = call("sys_wait_child")


def observations(messages):
    return [json.loads(m["content"])["kernel_observation"] for m in messages
            if m["role"] == "user" and m["content"].startswith('{"kernel_observation"')]


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
async def launch(tmp_path):
    kernels = []

    async def create(scripts=None, *, driver=None, clock=time.time, name="kernel.db", **options):
        gateway = SyscallGateway()
        register_ipc(gateway)
        register_sync(gateway)
        kernel = Kernel(SQLiteStorage(tmp_path / name), driver or MockLLMDriver(scripts=scripts),
                        KernelConfig(scheduler=SchedulerConfig(**options)), gateway=gateway, clock=clock)
        kernels.append(kernel)
        await kernel.boot()
        return kernel

    yield create
    for kernel in kernels:
        await kernel.close()


async def drain(kernel, timeout=3):
    await asyncio.wait_for(kernel.run_until_idle(), timeout)


async def run_to(kernel, pid, state):
    reached = asyncio.Event()

    def stop_at(event):
        if event["pid"] == pid and event["status"] == state.value:
            reached.set()
            kernel.stop()

    remove = kernel.on_event(stop_at)
    try:
        await asyncio.wait_for(kernel.run(), 3)
        assert reached.is_set()
    finally:
        remove()


async def test_slow_worker_no_lost_reply_or_polling(launch):
    class Collector(MockLLMDriver):
        async def step(self, messages, available_syscalls):
            meta = json.loads(messages[0]["content"])["mini_agent_os"]
            if meta["pid"] == 1 and meta["step_count"] == 5:
                letters = [m["payload"] for o in observations(messages) for m in o.get("messages", [])]
                return call("sys_exit", result="+".join(letters))
            return await super().step(messages, available_syscalls)

    # A sends on step 2. B works for six steps before sending on step 7.
    driver = Collector(scripts={
        1: [SPAWN, SPAWN, call("sys_wait_child", child_pid=2), WAIT, WAIT],
        2: [NOOP, call("sys_send_msg", to_pid=1, payload="A"), EXIT],
        3: [NOOP] * 6 + [call("sys_send_msg", to_pid=1, payload="B"), EXIT],
    })
    k = await launch(driver=driver)
    await k.submit("collect")
    await drain(k)
    parent = await k.storage.get_process(1)
    assert (parent.status, parent.result, parent.step_count, parent.token_used) == (S.TERMINATED, "A+B", 6, 60)
    assert (await k.storage.process_counts(1))["unread_ipc"] == 0
    events = await k.storage.get_events(1, 100)
    assert [e["summary"] for e in events if e["event_type"] == "WAKE"] == ["sys_wait_child", "sys_wait_msg"]
    assert sum(e["event_type"] == "INFERENCE" for e in events) == 6
    for state in ("WAITING_CHILD", "WAITING_MSG"):
        assert any(e["summary"] == f"RUNNING -> {state}" for e in events)


async def test_immediate_wait_for_finished_child_unread_mail_and_invalid_pid(launch):
    k = await launch({
        1: [call("sys_spawn", goal="sender", priority=0), call("sys_wait_child", child_pid=2),
            WAIT, ANY, call("sys_wait_child", child_pid=99), EXIT],
        2: [call("sys_send_msg", to_pid=1, payload="ready"), EXIT],
    })
    await k.submit("collect")
    await drain(k)
    obs = observations(await k.storage.get_messages(1))
    assert obs[1]["pid"] == 2 and obs[1]["result"] == "done"
    assert obs[2]["messages"][0]["payload"] == "ready"
    assert obs[3]["children"][0]["status"] == "TERMINATED"
    assert obs[4]["error"] == "NOT_DIRECT_CHILD"
    assert not any(e["event_type"] == "WAIT" for e in await k.storage.get_events(1))


async def test_wait_any_ignores_old_exits_and_reports_abnormal_child_after_reboot(launch):
    scripts = {1: [call("sys_spawn", goal="first", priority=0), SPAWN, ANY, EXIT],
               2: [EXIT], 3: [ASK]}
    k = await launch(scripts)
    await k.submit("parent")
    await run_to(k, 1, S.WAITING_CHILD)
    assert (await k.storage.get_process(1)).status == S.WAITING_CHILD
    await k.close()
    k = await launch(scripts)
    assert (await k.storage.get_process(1)).status == S.WAITING_CHILD
    await k.kill(3)
    assert (await k.storage.get_process(1)).status == S.READY
    obs = observations(await k.storage.get_messages(1))[-1]
    assert obs["pid"] == 3 and obs["status"] == "KILLED" and obs["error_reason"] == "USER_KILLED"
    assert any(e["event_type"] == "CHILD_EXITED_ABNORMALLY" for e in await k.storage.get_events(1))
    await drain(k)


async def test_short_timers_do_not_use_model_steps(launch):
    k = await launch({1: [call("sys_sleep", seconds=0.04), call("sys_wait_msg", timeout_sec=0.04), EXIT]})
    await k.submit("timer")
    start = time.monotonic()
    await drain(k)
    assert 0.075 <= time.monotonic() - start < 2
    assert k.llm_driver.calls == [1, 1, 1]
    sleep, msg = observations(await k.storage.get_messages(1))
    assert sleep["ok"] and sleep["event"] == "WAIT_TIMEOUT"
    assert not msg["ok"] and msg["error"] == "WAIT_TIMEOUT"


@pytest.mark.parametrize("request_call,status,seconds", [(WAIT, S.WAITING_MSG, 30), (SLEEP, S.SLEEPING, 1)])
async def test_absolute_wait_and_expired_boot(launch, request_call, status, seconds):
    scripts = {1: [request_call, EXIT]}
    clock = Clock()
    k = await launch(scripts, clock=clock)
    await k.submit("restart")
    blocked = await k.step_once()
    assert blocked.status == status and blocked.wait_until == 1000 + seconds
    await k.close()
    clock.now += 0.4
    k = await launch(scripts, clock=clock)
    assert (await k.storage.get_process(1)) == blocked
    assert await k.step_once() is None
    await k.close()
    clock.now += seconds
    k = await launch(scripts, clock=clock)
    ready = await k.storage.get_process(1)
    assert ready.status == S.READY and ready.wait_until is None and ready.step_count == 1
    assert observations(await k.storage.get_messages(1))[-1]["event"] == "WAIT_TIMEOUT"
    await drain(k)
    assert k.llm_driver.calls == [1]


@pytest.mark.parametrize("during_downtime", [True, False])
async def test_reboot_mail_delivery_consumed_exactly_once(launch, during_downtime):
    scripts = {1: [WAIT, EXIT], 2: [call("sys_send_msg", to_pid=1, payload="hello"), EXIT]}
    k = await launch(scripts)
    await k.submit("wait")
    await k.step_once()
    await k.submit("send")
    if during_downtime:
        async with k.storage.transaction() as tx:
            await tx.send_msg(2, 1, "hello")
        await k.kill(2)
    await k.close()
    k = await launch(scripts)
    assert (await k.storage.get_process(1)).status == (S.READY if during_downtime else S.WAITING_MSG)
    await drain(k)
    assert (await k.storage.process_counts(1))["unread_ipc"] == 0
    assert [m["payload"] for o in observations(await k.storage.get_messages(1))
            for m in o.get("messages", [])] == ["hello"]


async def test_expired_wait_leaves_late_mail_unread_for_next_step(launch):
    clock = Clock()
    scripts = {1: [WAIT, WAIT, EXIT], 2: [EXIT]}
    k = await launch(scripts, clock=clock)
    await k.submit("receiver")
    await k.step_once()
    await k.submit("sender")
    clock.now += 31
    async with k.storage.transaction() as tx:
        await tx.send_msg(2, 1, "late")
    await k.close()
    k = await launch(scripts, clock=clock)
    assert (await k.storage.process_counts(1))["unread_ipc"] == 1
    assert observations(await k.storage.get_messages(1))[-1]["error"] == "WAIT_TIMEOUT"
    await drain(k)
    assert observations(await k.storage.get_messages(1))[-1]["messages"][0]["payload"] == "late"
    assert (await k.storage.process_counts(1))["unread_ipc"] == 0


async def test_aging_wins_against_new_priority_zero_work(launch):
    clock = Clock()
    k = await launch(clock=clock, aging_interval_sec=0.05)
    low = await k.submit("old", priority=10)
    for _ in range(12):
        await k.submit("new", priority=0)
        chosen = await k.step_once()
        if chosen.pid == low:
            break
        clock.now += 0.051
    assert chosen.pid == low and chosen.status == S.TERMINATED
    assert len(k.llm_driver.calls) == 11


async def test_multiple_slots_reduce_wall_time_and_never_reenter_pid(launch):
    class Timed(MockLLMDriver):
        peak = 0
        def __init__(self):
            super().__init__(default_script=[NOOP, EXIT], delay=0.1)
            self.active = set()

        async def step(self, messages, available_syscalls):
            pid = json.loads(messages[0]["content"])["mini_agent_os"]["pid"]
            assert pid not in self.active
            self.active.add(pid)
            self.peak = max(self.peak, len(self.active))
            try:
                return await super().step(messages, available_syscalls)
            finally:
                self.active.remove(pid)

    times = []
    for slots in (1, 2):
        driver = Timed()
        k = await launch(driver=driver, name=f"{slots}.db", max_concurrent_llm=slots)
        await k.submit("A")
        await k.submit("B")
        start = time.monotonic()
        await drain(k)
        times.append(time.monotonic() - start)
        assert driver.peak == slots
        assert all(p.status == S.TERMINATED and p.step_count == 2 for p in await k.storage.list_processes())
    assert times[1] < times[0] * 0.8


@pytest.mark.parametrize("shared", [True, False])
async def test_tree_budget_closes_waiting_parent_and_does_not_charge_other_trees(launch, shared):
    k = await launch({1: [SPAWN, ANY, EXIT], 2: [call("sys_noop", tokens=80), EXIT]},
                     shared_tree_budget=shared)
    await k.submit("root", token_budget=100)
    await drain(k)
    parent, child = await k.storage.list_processes()
    assert child.root_pid == parent.root_pid == parent.pid
    if shared:
        assert all(p.error_reason == "QUOTA_EXCEEDED" for p in (parent, child))
        assert parent.token_used + child.token_used == 100
    else:
        assert parent.status == S.TERMINATED
    other = await k.submit("independent")
    await drain(k)
    assert (await k.storage.get_process(other)).status == S.TERMINATED


async def test_concurrent_shared_settlement_accounts_inflight_overrun(launch):
    driver = MockLLMDriver(scripts={1: [SPAWN, call("sys_noop", tokens=64), EXIT],
                                    2: [call("sys_noop", tokens=64), EXIT]}, delay=0.06)
    k = await launch(driver=driver, max_concurrent_llm=2)
    await k.submit("shared", token_budget=70)
    await drain(k)
    rows = await k.storage.list_processes()
    assert [p.token_used for p in rows] == [74, 64]
    assert all(p.status == S.KILLED and p.error_reason == "QUOTA_EXCEEDED" for p in rows)
    assert len(driver.calls) == 3


@pytest.mark.parametrize("first", [None, WAIT, SLEEP])
async def test_pause_resume_persist_and_cancel_wait(launch, first):
    scripts = {1: [first, EXIT] if first else [EXIT]}
    k = await launch(scripts)
    await k.submit("pause")
    if first:
        await k.step_once()
    shell = ShellController(k)
    assert "PAUSED" in await shell.execute("pause 1")
    assert "PAUSED" in await shell.execute("ps")
    await k.close()
    k = await launch(scripts)
    assert await k.step_once() is None
    assert (await k.storage.get_process(1)).status == S.PAUSED
    if first:
        interrupted = observations(await k.storage.get_messages(1))[-1]
        assert interrupted["error"] == "WAIT_INTERRUPTED" and interrupted["syscall"] == first.request.syscall
        assert not k.scheduler.deadlines
    assert "READY" in await ShellController(k).execute("resume 1")
    await drain(k)
    assert (await k.storage.get_process(1)).status == S.TERMINATED
    with pytest.raises(InvalidStateTransitionError):
        await k.resume(1)


@pytest.mark.parametrize("during_io", [False, True])
async def test_pause_inflight_stops_at_step_boundary(launch, during_io):
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold():
        entered.set()
        await release.wait()

    async def tool(pid, args):
        await hold()
        return {"data": "saved"}

    class Driver(MockLLMDriver):
        async def step(self, messages, available_syscalls):
            if not during_io and not entered.is_set():
                await hold()
            return await super().step(messages, available_syscalls)

    k = await launch(driver=Driver(default_script=[call("hold") if during_io else NOOP, EXIT]))
    k.gateway.register(SyscallSpec("hold", SyscallArgs, PermissionLevel.L0, tool))
    await k.submit("in flight")
    runner = asyncio.create_task(k.run_until_idle())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        pending = await k.pause(1)
        assert pending.status == (S.WAITING_IO if during_io else S.RUNNING)
        assert pending.pause_requested
    finally:
        release.set()
        await asyncio.wait_for(runner, 2)
    paused = await k.storage.get_process(1)
    assert paused.status == S.PAUSED and not paused.pause_requested and paused.step_count == 1
    assert observations(await k.storage.get_messages(1))[-1]["ok"]
    await k.resume(1)
    await drain(k)
    assert (await k.storage.get_process(1)).status == S.TERMINATED


async def test_kill_tree_cancels_running_and_io_and_leaves_other_root(launch):
    model, io = asyncio.Event(), asyncio.Event()
    cancelled = set()

    async def blocked(event, pid):
        event.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.add(pid)

    async def tool(pid, args):
        await blocked(io, pid)

    class Driver(MockLLMDriver):
        async def step(self, messages, available_syscalls):
            if json.loads(messages[0]["content"])["mini_agent_os"]["pid"] == 3:
                await blocked(model, 3)
            return await super().step(messages, available_syscalls)

    driver = Driver(scripts={1: [SPAWN, WAIT], 2: [SPAWN, call("long_io")]})
    k = await launch(driver=driver, max_concurrent_llm=2)
    k.gateway.register(SyscallSpec("long_io", SyscallArgs, PermissionLevel.L0, tool))
    await k.submit("tree")
    runner = asyncio.create_task(k.run())
    try:
        await asyncio.wait_for(asyncio.gather(model.wait(), io.wait()), 3)
        assert [p.root_pid for p in await k.storage.list_processes()] == [1, 1, 1]
        assert "1, 2, 3" in await asyncio.wait_for(ShellController(k).execute("kill-tree 1"), 3)
        assert cancelled == {2, 3}
        assert all(p.status == S.KILLED and p.error_reason == "USER_KILLED_TREE"
                   for p in await k.storage.list_processes())
        for pid in (1, 2, 3):
            assert any(e["event_type"] == "KILLED" for e in await k.storage.get_events(pid))
        done = asyncio.Event()
        k.on_event(lambda e: done.set() if e["event_type"] == "EXIT" else None)
        await k.submit("unrelated")
        await asyncio.wait_for(done.wait(), 2)
    finally:
        k.stop()
        await asyncio.wait_for(runner, 3)


async def test_web_controls_and_wait_timeout(launch):
    k = await launch({1: [SPAWN, call("sys_wait_child", timeout_sec=0.08), ASK], 2: [WAIT, EXIT]})
    app = create_app(k)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            await client.post("/api/processes", json={"goal": "web"})

            async def poll():
                while (await k.storage.get_process(1)).status != S.WAITING_HUMAN:
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(poll(), 2)
            assert observations(await k.storage.get_messages(1))[-1]["error"] == "WAIT_TIMEOUT"
            url = "/api/processes/2"
            assert (await client.get(url)).json()["status"] == "WAITING_MSG"
            assert (await client.post(url + "/pause")).json()["status"] == "PAUSED"
            assert (await client.post(url + "/pause")).status_code == 409
            assert (await client.post(url + "/resume")).status_code == 200
            result = await client.post("/api/processes/1/kill-tree")
            assert result.status_code == 200 and 1 in result.json()["killed_pids"]
            assert (await client.post("/api/processes/1/kill-tree")).status_code == 409
            assert (await client.post("/api/processes/999/kill-tree")).status_code == 404


async def test_legacy_migration_preserves_rows_indexes_and_foreign_keys(launch, tmp_path):
    path = tmp_path / "kernel.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE processes(
                pid INTEGER PRIMARY KEY AUTOINCREMENT, parent_pid INTEGER REFERENCES processes(pid),
                goal TEXT, status TEXT CHECK(status IN ('READY','RUNNING','WAITING_IO','WAITING_HUMAN','KILLED','TERMINATED')),
                priority INTEGER, token_used INTEGER, token_budget INTEGER, step_count INTEGER, max_steps INTEGER,
                pending_syscall_json TEXT, result TEXT, error_reason TEXT, last_run_at REAL, created_at TEXT, updated_at TEXT
            );
            CREATE INDEX legacy_priority ON processes(priority);
            INSERT INTO processes VALUES(1,NULL,'root','TERMINATED',5,20,500,2,20,NULL,'done',NULL,1,'2026-01-01','2026-01-01');
            INSERT INTO processes VALUES(2,1,'child','READY',5,0,100,0,20,NULL,NULL,NULL,0,'2026-01-01','2026-01-01');
            CREATE TABLE messages(id INTEGER PRIMARY KEY, pid INTEGER REFERENCES processes(pid), role TEXT,
                content TEXT, token_est INTEGER, is_paged_out INTEGER, created_at TEXT);
            INSERT INTO messages VALUES(8,2,'user','old goal',2,0,'2026-01-01');
        """)
    k = await launch({2: [WAIT, EXIT]})
    assert (await k.step_once()).status == S.WAITING_MSG
    await k.pause(2)
    await k.close()
    k = await launch()
    assert (await k.storage.get_process(1)).result == "done"
    child = await k.storage.get_process(2)
    assert (child.root_pid, child.status) == (1, S.PAUSED)
    assert (await k.storage.get_messages(2))[0]["content"] == "old goal"
    assert await k.submit("next") == 3
    with closing(sqlite3.connect(path)) as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert "legacy_priority" in [row[1] for row in conn.execute("PRAGMA index_list(processes)")]


async def test_deadline_wakes_even_when_model_slots_full(launch):
    entered, released = asyncio.Event(), asyncio.Event()
    class Driver(MockLLMDriver):
        async def step(self, messages, available_syscalls):
            if json.loads(messages[0]["content"])["mini_agent_os"]["pid"] == 2:
                entered.set()
                await released.wait()
            return await super().step(messages, available_syscalls)

    k = await launch(driver=Driver(scripts={1: [call("sys_sleep", seconds=0.12), EXIT]}))
    await k.submit("sleep")
    await k.submit("block")
    woke = asyncio.Event()
    k.on_event(lambda e: woke.set() if e["event_type"] == "WAIT_TIMEOUT" else None)
    task = asyncio.create_task(k.run_until_idle())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(woke.wait(), 2)
        assert (await k.storage.get_process(1)).status == S.READY
    finally:
        released.set()
        await asyncio.wait_for(task, 2)
