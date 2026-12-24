"""Offline IPC, checkpoint, paging and Shell acceptance."""
import asyncio
import json
import sqlite3
from contextlib import closing

import pytest

from mini_agent_os.config import IPCConfig, KernelConfig, MemoryConfig, PermissionPolicy
from mini_agent_os.drivers.llm import LLMResponse, MockLLMDriver
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.acb import ProcessStatus as S, SyscallRequest
from mini_agent_os.kernel.core import Kernel
from mini_agent_os.kernel.ports import BaseSummarizer
from mini_agent_os.kernel.syscall import SyscallGateway, SyscallValidationError
from mini_agent_os.shell.commands import ShellController
from mini_agent_os.syscalls.ipc import register_ipc
from mini_agent_os.syscalls.memory import register_memory


def call(name, **args):
    return LLMResponse(request=SyscallRequest(syscall=name, args=args), tokens_used=10)


EXIT = call("sys_exit", result="done")
NOOP = call("sys_noop")
READ = call("sys_read_msg")
ASK = call("sys_ask_human", question="Continue?")


def observations(history, name):
    results = []
    for m in history:
        if m["role"] == "user" and m["content"].startswith('{"kernel_observation"'):
            output = json.loads(m["content"])["kernel_observation"]
            if output.get("syscall") == name:
                results.append(output)
    return results


def gateway(approval=False):
    tools = SyscallGateway(PermissionPolicy(require_l1_approval=approval))
    register_ipc(tools)
    register_memory(tools)
    return tools


@pytest.fixture
async def launch(tmp_path):
    kernels = []

    async def start(scripts=None, *, driver=None, approval=False, summarizer=None, **settings):
        kernel = Kernel(SQLiteStorage(tmp_path / "test.db"), driver or MockLLMDriver(scripts=scripts),
                        KernelConfig(**settings), gateway=gateway(approval), summarizer=summarizer)
        kernels.append(kernel)
        await kernel.boot()
        return kernel

    yield start
    for kernel in kernels:
        await kernel.close()


async def test_workers_collect_results_and_restart_mailbox(launch):
    scripts = {
        1: [call("sys_spawn", goal="A"), call("sys_spawn", goal="B"),
            call("sys_list_children"), ASK, READ, READ, EXIT],
        2: [call("sys_send_msg", to_pid=1, payload="alpha"), EXIT],
        3: [call("sys_send_msg", to_pid=1, payload="beta"), EXIT],
    }

    class Collector(MockLLMDriver):
        async def step(self, messages, available_syscalls):
            meta = json.loads(messages[0]["content"])["mini_agent_os"]
            if meta["pid"] == 1 and meta["step_count"] == 6:
                letters = observations(messages, "sys_read_msg")[0]["messages"]
                return call("sys_exit", result="+".join(m["payload"] for m in letters))
            return await super().step(messages, available_syscalls)

    kernel = await launch(scripts)
    await kernel.submit("collect")
    await kernel.run_until_idle()
    parent, *children = await kernel.storage.list_processes()
    assert parent.status == S.WAITING_HUMAN
    assert [(p.pid, p.parent_pid, p.status) for p in children] == [(2, 1, S.TERMINATED), (3, 1, S.TERMINATED)]
    history = await kernel.storage.get_messages(1)
    assert [r["child_pid"] for r in observations(history, "sys_spawn")] == [2, 3]
    listing = observations(history, "sys_list_children")[0]["children"]
    assert [p["pid"] for p in listing] == [2, 3]
    assert set(listing[0]) == {"pid", "status", "step_count", "token_used", "result", "error_reason"}
    assert "IPC_SEND" in await ShellController(kernel).execute("logs 2")
    await kernel.close()

    kernel = await launch(driver=Collector(scripts=scripts))
    shell = ShellController(kernel)
    assert "PPID" in await shell.execute("ps")
    assert "unread_ipc 2" in " ".join((await shell.execute("show 1")).split())
    await kernel.resume_human(1, "yes")
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(1)).result == "alpha+beta"
    reads = observations(await kernel.storage.get_messages(1), "sys_read_msg")
    assert [m["from_pid"] for m in reads[0]["messages"]] == [2, 3]
    assert not reads[1]["messages"]
    logs = await shell.execute("logs 1 --tail 100")
    assert logs.count("IPC_READ") == 2 and logs.count("SPAWN") == 2
    await kernel.close()
    kernel = await launch()
    assert (await kernel.storage.process_counts(1))["unread_ipc"] == 0
    with closing(sqlite3.connect(kernel.storage.path)) as db:
        assert db.execute("SELECT payload, is_read FROM ipc_messages ORDER BY id").fetchall() == [
            ("alpha", 1), ("beta", 1)]


async def test_spawn_depth_lifetime_limit_and_per_child_budget(launch):
    spawn = call("sys_spawn", goal="child", token_budget=10000, priority=0, max_steps=8)
    kernel = await launch({1: [spawn, spawn, EXIT], 2: [call("sys_spawn", goal="leaf"), EXIT],
                           3: [spawn, EXIT]},
                          ipc=IPCConfig(max_children_per_parent=1, default_child_budget=42))
    await kernel.submit("root", token_budget=110)
    await kernel.run_until_idle()
    parent, child, leaf = await kernel.storage.list_processes()
    assert (child.priority, child.max_steps, child.token_budget) == (0, 8, 100)
    assert leaf.parent_pid == child.pid and leaf.token_budget == 42
    for p, reason in [(parent, "MAX_CHILDREN_PER_PARENT"), (leaf, "MAX_SPAWN_DEPTH")]:
        data = observations(await kernel.storage.get_messages(p.pid), "sys_spawn")[-1]
        assert data["error"] == "Permission Denied" and data["reason"] == reason
        assert p.status == S.TERMINATED


async def test_l1_approval_and_rejection(launch):
    scripts = {1: [call("sys_spawn", goal="worker"), EXIT],
               2: [call("sys_send_msg", to_pid=1, payload="not approved"), EXIT]}
    kernel = await launch(scripts, approval=True)
    await kernel.submit("root")
    await kernel.run_until_idle()
    assert len(await kernel.storage.list_processes()) == 1
    await kernel.close()
    kernel = await launch(scripts, approval=True)
    await kernel.approve_syscall(1)
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(2)).status == S.WAITING_HUMAN
    await kernel.reject_syscall(2)
    await kernel.run_until_idle()
    assert (await kernel.storage.process_counts(1))["unread_ipc"] == 0


async def test_invalid_recipient_and_atomic_ordered_reads(launch):
    script = [call("sys_send_msg", to_pid=pid, payload=str(i)) for i, pid in enumerate((1, 999, 2, 2, 2))]
    kernel = await launch({1: [*script, EXIT]})
    await kernel.submit("sender")
    await kernel.submit("receiver")
    await kernel.run_until_idle()
    sent = observations(await kernel.storage.get_messages(1), "sys_send_msg")
    assert [r.get("error") for r in sent[:2]] == ["INVALID_RECIPIENT"] * 2

    async def read():
        async with kernel.storage.transaction() as tx:
            return [m["payload"] for m in await tx.read_msg(2, 2)]

    assert await asyncio.gather(read(), read()) == [["2", "3"], ["4"]]
    assert await read() == []


@pytest.mark.parametrize("name,args", [
    ("sys_read_msg", {"limit": 51}), ("sys_read_msg", {"limit": True}),
    ("sys_read_msg", {"to_pid": 2}), ("sys_send_msg", {"to_pid": 2, "payload": "中" * 2731}),
    ("sys_spawn", {"goal": "a", "parent_pid": 2}), ("sys_spawn", {"goal": "a", "priority": "2"}),
    ("sys_recall_memory", {}), ("sys_recall_memory", {"query": " "}),
    ("sys_recall_memory", {"query": "key", "pid": 2}),
])
def test_strict_arguments(name, args):
    with pytest.raises(SyscallValidationError):
        gateway().prepare(SyscallRequest(syscall=name, args=args))


async def test_rollback_keeps_unread_message_when_observation_fails(launch):
    kernel = await launch({1: [call("sys_send_msg", to_pid=2, payload="saved"), EXIT], 2: [ASK, READ, EXIT]})
    await kernel.submit("source")
    await kernel.submit("reader")
    await kernel.run_until_idle()
    await kernel.resume_human(2, "yes")
    with closing(sqlite3.connect(kernel.storage.path)) as db:
        db.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON kernel_events
                      WHEN NEW.event_type='IPC_READ' BEGIN SELECT RAISE(ABORT,'rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        await kernel.run_until_idle()
    assert (await kernel.storage.process_counts(2))["unread_ipc"] == 1
    assert not observations(await kernel.storage.get_messages(2), "sys_read_msg")
    assert (await kernel.storage.get_process(2)).status == S.WAITING_IO


class TraceDriver(MockLLMDriver):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.contexts = []

    async def step(self, messages, available_syscalls):
        self.contexts.append(messages)
        return await super().step(messages, available_syscalls)


async def test_paging_fts_exact_recall_and_restart_isolation(launch):
    query = call("sys_recall_memory", query='vault-key:* ("秘密")')
    exact = call("sys_recall_memory", page_id=1)
    script = [NOOP, NOOP, NOOP, query, exact, EXIT]
    driver = TraceDriver(default_script=script)
    kernel = await launch(driver=driver, memory=MemoryConfig(page_out_threshold_tokens=200))
    goal = "vault-key 秘密 " + "z" * 4800
    pid = await kernel.submit(goal)
    for _ in range(3):
        await kernel.step_once()
    before = await kernel.storage.get_active_messages(pid)
    assert len(before) == 7
    await kernel.run_until_idle()
    history = await kernel.storage.get_messages(pid)
    assert all(m["token_est"] == max(1, len(m["content"].encode("utf-8")) // 3) for m in history)
    assert history[0]["is_paged_out"] and history[0]["content"] == goal
    assert not any(m["content"].startswith("[Memory Page #") for m in history)
    first_paged = driver.contexts[3]
    assert first_paged[0]["role"] == "system"
    assert first_paged[1]["content"].startswith("[Memory Page #1]")
    assert [m["content"] for m in first_paged[2:]] == [m["content"] for m in before[1:]]
    assert sum(len(m["content"]) for m in first_paged) < len(goal)
    assert not any(m["is_paged_out"] for m in history[-4:])
    recalled = observations(history, "sys_recall_memory")
    assert len(recalled) == 2
    for result in recalled:
        page = result["pages"][0]
        assert page["page_id"] == 1 and "vault-key 秘密" in page["raw_content"]
        assert len(page["raw_content"]) == 4000
    events = await kernel.storage.get_events(pid, 100)
    out = next(e for e in events if e["event_type"] == "MEMORY_PAGE_OUT")
    assert json.loads(out["detail_json"]) == {"count": 1, "page_id": 1, "tokens_freed": before[0]["token_est"]}
    assert len([e for e in events if e["event_type"] == "MEMORY_PAGE_IN"]) == 2
    assert (await kernel.storage.get_process(pid)).token_used == 60
    counts = await kernel.storage.process_counts(pid)
    assert f"memory_pages {counts['memory_pages']}" in " ".join((await ShellController(kernel).execute("show 1")).split())
    await kernel.close()

    other = TraceDriver(default_script=[query, exact, call("sys_recall_memory", query='("*:-'), EXIT])
    kernel = await launch(driver=other)
    assert (await kernel.storage.page_summaries(pid))[0]["page_id"] == 1
    pid2 = await kernel.submit("separate reader")
    await kernel.run_until_idle()
    misses = observations(await kernel.storage.get_messages(pid2), "sys_recall_memory")
    assert len(misses) == 3 and all(r["ok"] and r["pages"] == [] for r in misses)
    assert "[Memory Page #1]" not in str(other.contexts)
    assert "z" * 60 not in str(other.contexts)


async def test_oldest_half_and_summary_replacement(launch):
    class Summary(BaseSummarizer):
        async def summarize(self, messages):
            return " / ".join(m["content"] for m in messages)

    kernel = await launch(memory=MemoryConfig(page_out_threshold_tokens=1, keep_recent_messages=2),
                          summarizer=Summary())
    pid = await kernel.submit("first")
    acb = await kernel.storage.get_process(pid)
    await kernel.storage.checkpoint(acb, [{"role": "user", "content": str(i)} for i in range(2, 9)])
    event = await kernel.memory_manager.maybe_page_out(pid)
    assert json.loads(event.detail_json)["count"] == 3
    assert await kernel.storage.page_summaries(pid) == [{"page_id": 1, "summary": "first / 2 / 3"}]
    assert [m["content"] for m in await kernel.storage.get_active_messages(pid)] == list("45678")
    assert (await kernel.storage.get_process(pid)).step_count == 0


async def test_page_out_rollback_and_old_zero_estimates(launch):
    kernel = await launch(memory=MemoryConfig(page_out_threshold_tokens=5, keep_recent_messages=1))
    pid = await kernel.submit("legacy 旧消息")
    acb = await kernel.storage.get_process(pid)
    await kernel.storage.checkpoint(acb, [{"role": "user", "content": "hello"}] * 3)
    with closing(sqlite3.connect(kernel.storage.path)) as db:
        db.execute("""CREATE TRIGGER fail_archive BEFORE INSERT ON kernel_events
                      WHEN NEW.event_type='MEMORY_PAGE_OUT' BEGIN SELECT RAISE(ABORT, 'rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        await kernel.memory_manager.maybe_page_out(pid)
    assert not await kernel.storage.page_summaries(pid)
    assert len(await kernel.storage.get_active_messages(pid)) == 4
    with closing(sqlite3.connect(kernel.storage.path)) as db:
        assert db.execute("SELECT count(*) FROM memory_pages_fts WHERE memory_pages_fts MATCH 'legacy'").fetchone()[0] == 0
        db.execute("UPDATE messages SET token_est=0")
        db.commit()
    await kernel.close()
    kernel = await launch()
    messages = await kernel.storage.get_messages(pid)
    assert messages[0]["token_est"] == len("legacy 旧消息".encode()) // 3


async def test_paging_threshold_is_strict_and_recent_messages_survive(launch):
    kernel = await launch(memory=MemoryConfig(page_out_threshold_tokens=3, keep_recent_messages=1))
    pid = await kernel.submit("abc")
    acb = await kernel.storage.get_process(pid)
    await kernel.storage.checkpoint(acb, [{"role": "user", "content": "xyz"}] * 2)
    assert await kernel.memory_manager.maybe_page_out(pid) is None
    await kernel.storage.checkpoint(acb, [{"role": "user", "content": "最近"}])
    assert await kernel.memory_manager.maybe_page_out(pid) is not None
    assert (await kernel.storage.get_active_messages(pid))[-1]["content"] == "最近"


async def test_chinese_substring_recall_stays_in_callers_pages(launch):
    query = call("sys_recall_memory", query="山茶花")
    kernel = await launch({1: [NOOP, NOOP, query, EXIT], 2: [query, EXIT]},
                          memory=MemoryConfig(page_out_threshold_tokens=1, keep_recent_messages=2))
    await kernel.submit("请记住山茶花的颜色")
    await kernel.run_until_idle()
    await kernel.submit("unrelated")
    await kernel.run_until_idle()
    found = observations(await kernel.storage.get_messages(1), "sys_recall_memory")[0]["pages"]
    assert len(found) == 1 and "山茶花" in found[0]["raw_content"]
    assert observations(await kernel.storage.get_messages(2), "sys_recall_memory")[0]["pages"] == []


async def test_failed_spawn_does_not_publish_child_or_queue_it(launch):
    kernel = await launch({1: [call("sys_spawn", goal="uncommitted"), EXIT]})
    await kernel.submit("parent")
    events = []
    kernel.on_event(events.append)
    with closing(sqlite3.connect(kernel.storage.path)) as db:
        db.execute("""CREATE TRIGGER fail_spawn BEFORE INSERT ON kernel_events
                      WHEN NEW.event_type='SPAWN' BEGIN SELECT RAISE(ABORT,'rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        await kernel.run_until_idle()
    assert [p.pid for p in await kernel.storage.list_processes()] == [1]
    assert not kernel.scheduler
    assert all(e["pid"] == 1 and e["event_type"] != "SPAWN" for e in events)
