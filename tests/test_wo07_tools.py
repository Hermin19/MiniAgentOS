"""WO07: offline workspace, grant isolation, audit and resource snapshots."""
import asyncio
import json
import os
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timezone

import pytest

from mini_agent_os.config import PermissionPolicy, SandboxConfig
from mini_agent_os.drivers.llm import LLMResponse, MockLLMDriver
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.acb import ProcessStatus as S, SyscallRequest
from mini_agent_os.kernel.core import Kernel
from mini_agent_os.kernel.syscall import SyscallGateway, SyscallValidationError
from mini_agent_os.shell.commands import ShellController
from mini_agent_os.syscalls.fs import FileSandbox
from mini_agent_os.syscalls.registry import register_tools


def call(name, **args):
    return LLMResponse(request=SyscallRequest(syscall=name, args=args), tokens_used=10)


EXIT = call("sys_exit", result="done")
ASK = call("sys_ask_human", question="continue?")
INFO = call("sys_get_process_info")
LIST = call("sys_list_shared_files")
READ = call("sys_read_shared_file", grant_id=1)
IMPORT = call("sys_import_shared_file", grant_id=1, dest_path="inbox/copy")
SHARE = call("sys_share_file", path="data/report.csv", target_pid=1)


def observations(messages, name=None):
    results = [json.loads(m["content"])["kernel_observation"] for m in messages
               if m["role"] == "user" and m["content"].startswith('{"kernel_observation"')]
    return [r for r in results if not name or r["syscall"] == name]


@pytest.fixture
def files(tmp_path):
    return FileSandbox(SandboxConfig(workspace_root=tmp_path / "workspaces"))


@pytest.fixture
def invoke(files):
    gateway = SyscallGateway()
    files.register(gateway)

    async def run(name, **args):
        prepared = gateway.prepare(SyscallRequest(syscall=name, args=args))
        return await gateway.execute(1, prepared)

    return run


@pytest.fixture
async def launch(tmp_path, files):
    kernels = []

    async def start(scripts, *, approval=False, driver=None):
        storage = SQLiteStorage(tmp_path / "os.db")
        gateway = SyscallGateway(PermissionPolicy(require_l1_approval=approval))
        register_tools(gateway, files, storage)
        k = Kernel(storage, driver or MockLLMDriver(scripts=scripts), gateway=gateway,
                   clock=lambda: 1735689600.25)
        kernels.append(k)
        await k.boot()
        return k

    yield start
    for k in kernels:
        await k.close()


def link_dir(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


async def test_recursive_search_grep_and_bounds(files, invoke):
    root = files.workspace(1)
    for _ in range(2):
        assert (await invoke("sys_mkdir", path="src/nested"))["ok"]
    assert not (await invoke("sys_mkdir", path="absent/dir", parents=False))["ok"]
    (root / "src/a.py").write_bytes(b"Hello\nhello 123\n" + b"x" * 400)
    (root / "src/nested/b.py").write_bytes(b"Hello 234\n")
    (root / "src/image").write_bytes(b"hello\x00")
    (root / "large").write_bytes(b"hello\n" + b"a" * (1024 * 1024))
    assert (await invoke("sys_mkdir", path="src/a.py"))["error"] == "FILE_EXISTS"
    matches = await invoke("sys_search_file", path="src", pattern="**/*.py")
    assert matches["paths"] == ["src/a.py", "src/nested/b.py"] and not matches["truncated"]
    assert (await invoke("sys_search_file", pattern="src/**/*.py"))["paths"] == matches["paths"]
    partial = await invoke("sys_search_file", max_results=2)
    assert partial["paths"] == ["large", "src"] and partial["truncated"]
    assert "src/nested" in (await invoke("sys_search_file"))["paths"]
    plain = await invoke("sys_grep", pattern="hello")
    assert plain["matches"] == [{"path": "src/a.py", "line_number": 2, "line": "hello 123"}]
    regex = await invoke("sys_grep", pattern=r"^HELLO \d+$", is_regex=True, case_sensitive=False)
    assert [m["line"] for m in regex["matches"]] == ["hello 123", "Hello 234"]
    limited = await invoke("sys_grep", pattern="hello", case_sensitive=False, max_matches=2)
    assert limited["truncated"] and len(limited["matches"]) == 2
    long = await invoke("sys_grep", path="src/a.py", pattern="xxx")
    assert long["matches"][0]["line"] == "x" * 300
    assert (await invoke("sys_grep", pattern="[", is_regex=True))["error"] == "INVALID_REGEX"
    with pytest.raises(SyscallValidationError):
        await invoke("sys_search_file", max_results=201)
    with pytest.raises(SyscallValidationError):
        await invoke("sys_grep", pattern="x", max_matches=True)


async def test_edit_refuses_ambiguous_missing_and_oversized_results(files, invoke):
    path = files.workspace(1) / "source"
    original = b"one\r\ntwo two\r\n"
    path.write_bytes(original)

    async def edit(old, new="new", **kwargs):
        return await invoke("sys_edit_file", path="source", old_text=old, new_text=new, **kwargs)

    with pytest.raises(SyscallValidationError):
        await edit("")
    assert (await edit("missing"))["error"] == "MATCH_NOT_FOUND"
    ambiguous = await edit("two")
    assert ambiguous["error"] == "AMBIGUOUS_MATCH" and ambiguous["match_count"] == 2
    assert (await edit("two", "x" * 530000, replace_all=True))["error"] == "FILE_TOO_LARGE"
    assert path.read_bytes() == original
    assert (await edit("one"))["replacements"] == 1
    assert (await edit("two", "三", replace_all=True))["replacements"] == 2
    assert path.read_bytes() == "new\r\n三 三\r\n".encode()


async def test_patch_multiple_hunks_atomic_context_and_deletions(files, invoke):
    path = files.workspace(1) / "src"
    original = b"first\r\nold\r\nmiddle\r\nlast\r\n"
    path.write_bytes(original)
    patch = ("--- a/src\n+++ b/src\n@@ -1,2 +1,3 @@ example\n first\n-old\n+new\n+added\n"
             "@@ -3,2 +4,2 @@\n middle\n-last\n+end\n")
    for bad in (patch.replace(" middle", " wrong"), patch.replace("-last", "-other"),
                patch.replace("+4,2", "+7,2"), patch + "--- a/other\n+++ b/other\n"):
        assert not (await invoke("sys_apply_patch", path="src", patch=bad))["ok"]
        assert path.read_bytes() == original
    assert (await invoke("sys_apply_patch", path="src", patch=patch))["hunks"] == 2
    assert path.read_bytes() == b"first\r\nnew\r\nadded\r\nmiddle\r\nend\r\n"


async def test_patch_zero_ranges_and_missing_newline(files, invoke):
    path = files.workspace(1) / "src"
    path.write_bytes(b"tail")
    patch = "@@ -0,0 +1 @@\n+first\n@@ -1 +2 @@\n-tail\n\\ No newline at end of file\n+last\n\\ No newline at end of file\n"
    assert (await invoke("sys_apply_patch", path="src", patch=patch))["ok"]
    assert path.read_bytes() == b"first\nlast"
    assert (await invoke("sys_apply_patch", path="src", patch="@@ -1 +0,0 @@\n-first\n"))["ok"]
    assert path.read_bytes() == b"last"


TOOLS = [("sys_mkdir", {}), ("sys_search_file", {}), ("sys_grep", {"pattern": "data"}),
         ("sys_edit_file", {"old_text": "data", "new_text": "new"}),
         ("sys_apply_patch", {"patch": "@@ -1 +1 @@\n-data\n+changed\n"})]


@pytest.mark.parametrize("name,args", TOOLS)
async def test_workspace_tools_reject_invalid_paths_and_external_links(files, invoke, name, args):
    outside = files.workspace(2)
    (outside / "private").write_bytes(b"data\n")
    link_dir(files.workspace(1) / "external", outside)
    for bad in ("../pid_2/private", "C:foo", "C:/Windows", r"\\server\share", "src:ads", "NUL.txt",
                "/absolute", "external/private"):
        assert (await invoke(name, path=bad, **args))["error"] == "Permission Denied"
    assert (outside / "private").read_bytes() == b"data\n"
    if name == "sys_search_file":
        assert not (await invoke(name))["paths"]
        assert (await invoke(name, pattern="../*"))["error"] == "Permission Denied"
    if name == "sys_grep":
        assert not (await invoke(name, **args))["matches"]


async def test_child_delivery_reboot_binary_import_and_audit(launch, files, tmp_path):
    class Messenger(MockLLMDriver):
        async def step(self, messages, available_syscalls):
            meta = json.loads(messages[0]["content"])["mini_agent_os"]
            if meta["pid"] == 2 and meta["step_count"] == 4:
                grants = observations(messages, "sys_share_file")
                return call("sys_send_msg", to_pid=1, payload=json.dumps([g["grant_id"] for g in grants]))
            return await super().step(messages, available_syscalls)

    binary = bytes(range(256)) * 5000
    scripts = {
        1: [call("sys_spawn", goal="prepare"), call("sys_wait_msg"), ASK, LIST, READ,
            call("sys_import_shared_file", grant_id=2, dest_path="results/image.bin"), EXIT],
        2: [call("sys_write_file", path="data/report.csv", content="id,value\n1,42\n"),
            call("sys_exec_py", code="from pathlib import Path; Path('sample.bin').write_bytes(bytes(range(256))*5000)"),
            SHARE, call("sys_share_file", path="sample.bin", target_pid=1), call("sys_noop"), EXIT],
        3: [LIST, READ, IMPORT, EXIT],
    }
    k = await launch(scripts, driver=Messenger(scripts=scripts))
    await k.submit("collect")

    # Stop at the approval checkpoint; the parent may already be waiting for mail.
    def stop_on_approval(event):
        if event["event_type"] == "APPROVAL_REQUIRED":
            k.stop()

    k.on_event(stop_on_approval)
    await asyncio.wait_for(k.run(), 3)
    assert (await k.storage.get_process(2)).status == S.WAITING_HUMAN
    await k.approve_syscall(2)
    await k.close()
    k = await launch(scripts, driver=Messenger(scripts=scripts))
    await asyncio.wait_for(k.run_until_idle(), 5)
    assert (await k.storage.get_process(1)).status == S.WAITING_HUMAN
    mail = observations(await k.storage.get_messages(1), "sys_wait_msg")[0]["messages"]
    assert json.loads(mail[0]["payload"]) == [1, 2]
    assert "FILE_SHARED" in await ShellController(k).execute("logs 2 --tail 50")
    await k.close()

    k = await launch(scripts)
    await k.resume_human(1, "continue")
    await k.submit("third party")
    await k.run_until_idle()
    assert all(p.status == S.TERMINATED for p in await k.storage.list_processes())
    history = await k.storage.get_messages(1)
    grants = observations(history, "sys_list_shared_files")[0]["grants"]
    assert [g["rel_path"] for g in grants] == ["data/report.csv", "sample.bin"]
    assert all(g["owner_pid"] == 2 and g["permission"] == "read" and g["created_at"] for g in grants)
    assert observations(history, "sys_read_shared_file")[0]["content"] == "id,value\n1,42\n"
    copied = observations(history, "sys_import_shared_file")[0]
    assert copied["bytes_copied"] == len(binary) and copied["dest_path"] == "results/image.bin"
    assert "content" not in copied and (files.workspace(1) / "results/image.bin").read_bytes() == binary
    assert (await k.storage.process_counts(1))["received_grants"] == 2
    events = await k.storage.get_events(1, 100)
    assert {"FILE_SHARE_READ", "FILE_IMPORTED"} <= {e["event_type"] for e in events}
    assert "id,value" not in json.dumps(events)
    listing, read, imported = observations(await k.storage.get_messages(3))
    assert listing["grants"] == []
    assert read["error"] == imported["error"] == "Permission Denied"
    assert not (files.workspace(3) / "inbox").exists()
    with closing(sqlite3.connect(tmp_path / "os.db")) as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.execute("SELECT count(*) FROM file_grants").fetchone() == (2,)


@pytest.mark.parametrize("change,expected", [("delete", "File Not Found"), ("link", "Permission Denied")])
async def test_revalidate_granted_path_after_change(launch, files, change, expected):
    k = await launch({1: [ASK, READ, IMPORT, EXIT], 2: [SHARE, EXIT]})
    await k.submit("recipient")
    await k.submit("owner")
    folder = files.workspace(2) / "data"
    folder.mkdir()
    source = folder / "report.csv"
    source.write_bytes(b"original")
    await k.run_until_idle()
    assert (await k.storage.get_file_grant(1, 1))["owner_pid"] == 2
    source.unlink()
    if change == "link":
        folder.rmdir()
        outside = files.workspace(3)
        (outside / "report.csv").write_bytes(b"private")
        link_dir(folder, outside)
    await k.resume_human(1, "read")
    await k.run_until_idle()
    results = observations(await k.storage.get_messages(1))
    assert [o["error"] for o in results] == [expected, expected]
    assert not (files.workspace(1) / "inbox").exists()
    assert not any(e["event_type"] in {"FILE_IMPORTED", "FILE_SHARE_READ"} for e in await k.storage.get_events(1))


async def test_share_invalid_targets_paths_and_read_only_permission(launch, files):
    k = await launch({1: [EXIT], 2: [call("sys_share_file", path=path, target_pid=target)
        for path, target in [("file", 2), ("file", 53), (".", 1), ("missing", 1), ("../x", 1),
                             ("ext/file", 1), ("C:x", 1), ("file:ads", 1)]] + [EXIT]})
    await k.submit("recipient")
    await k.submit("owner")
    (files.workspace(2) / "file").write_bytes(b"a")
    link_dir(files.workspace(2) / "ext", files.workspace(1))
    with pytest.raises(SyscallValidationError):
        k.gateway.prepare(call("sys_share_file", target_pid=1, path="file", permission="write").request)
    await k.run_until_idle()
    results = observations(await k.storage.get_messages(2))
    assert [o["error"] for o in results] == ["INVALID_RECIPIENT"] * 2 + [
        "INVALID_PATH_TYPE", "File Not Found"] + ["Permission Denied"] * 4
    assert not (await k.storage.process_counts(1))["received_grants"]


async def test_import_size_preview_no_clobber_destination_and_overwrite(launch, files):
    def copy(dest):
        return call("sys_import_shared_file", grant_id=1, dest_path=dest, overwrite=True)

    k = await launch({1: [ASK, READ, IMPORT, copy("ext/file"), copy("../out"), copy("bad:ads"),
                          copy("inbox/copy"), ASK, copy("inbox/copy"), EXIT], 2: [SHARE, EXIT]})
    await k.submit("recipient")
    await k.submit("owner")
    root = files.workspace(1)
    link_dir(root / "ext", files.workspace(2))
    dest = root / "inbox/copy"
    dest.parent.mkdir()
    dest.write_bytes(b"original")
    source = files.workspace(2) / "data/report.csv"
    source.parent.mkdir()
    source.write_bytes(b"A" * (files.config.max_import_bytes + 1))
    await k.run_until_idle()
    await k.resume_human(1, "start")
    await k.run_until_idle()
    read, *attempts = observations(await k.storage.get_messages(1))
    assert read["truncated"] and len(read["content"]) == 16384
    assert [o["error"] for o in attempts] == ["FILE_EXISTS"] + ["Permission Denied"] * 3 + ["FILE_TOO_LARGE"]
    assert dest.read_bytes() == b"original" and not (files.workspace(2) / "file").exists()
    source.write_bytes(b"\x00\xff")
    await k.resume_human(1, "retry")
    await k.run_until_idle()
    assert dest.read_bytes() == source.read_bytes()


async def test_runtime_info_uses_caller_and_injected_clock(launch):
    k = await launch({
        1: [call("sys_spawn", goal="worker", priority=9, token_budget=90, max_steps=6),
            call("sys_send_msg", to_pid=2, payload="inspect"), EXIT],
        2: [call("sys_get_time"), INFO, EXIT],
    })
    await k.submit("root", priority=1, token_budget=150)
    await k.run_until_idle()
    stamp, info = observations(await k.storage.get_messages(2))
    assert stamp["unix_timestamp"] == 1735689600.25
    assert datetime.fromisoformat(stamp["utc_iso"]) == datetime.fromtimestamp(1735689600.25, timezone.utc)
    assert (info["pid"], info["parent_pid"], info["root_pid"], info["priority"]) == (2, 1, 1, 9)
    assert (info["step_count"], info["max_steps"], info["steps_remaining"]) == (2, 6, 4)
    assert (info["token_used"], info["token_budget"]) == (20, 90)
    assert (info["tree_token_used"], info["tree_token_budget"], info["tree_token_remaining"]) == (50, 150, 100)
    assert (info["memory_pages_count"], info["unread_ipc_count"]) == (0, 1)
    with pytest.raises(SyscallValidationError):
        k.gateway.prepare(call("sys_get_process_info", pid=1).request)


async def test_l1_approval_for_grant_and_import(launch, files):
    k = await launch({1: [ASK, LIST, IMPORT, EXIT], 2: [SHARE, EXIT]}, approval=True)
    await k.submit("reader")
    await k.submit("writer")
    source = files.workspace(2) / "data/report.csv"
    source.parent.mkdir()
    source.write_bytes(b"approved")
    await k.run_until_idle()
    assert (await k.storage.get_process(2)).status == S.WAITING_HUMAN
    assert not await k.storage.get_file_grant(1, 1)
    await k.approve_syscall(2)
    await k.resume_human(1, "import")
    await k.run_until_idle()
    assert (await k.storage.get_process(1)).status == S.WAITING_HUMAN
    assert not (files.workspace(1) / "inbox/copy").exists()
    await k.reject_syscall(1)
    await k.run_until_idle()
    assert not (files.workspace(1) / "inbox/copy").exists()
    assert (await k.storage.get_process(1)).status == S.TERMINATED


async def test_grant_not_visible_if_audit_checkpoint_rolls_back(launch, files):
    k = await launch({1: [EXIT], 2: [SHARE, EXIT]})
    await k.submit("recipient")
    await k.submit("owner")
    source = files.workspace(2) / "data/report.csv"
    source.parent.mkdir()
    source.write_bytes(b"report")
    events = []
    k.on_event(events.append)
    with closing(sqlite3.connect(k.storage.path)) as db:
        db.execute("""CREATE TRIGGER fail_grant BEFORE INSERT ON kernel_events
                      WHEN NEW.event_type='FILE_SHARED' BEGIN SELECT RAISE(ABORT, 'rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        await k.run_until_idle()
    assert not (await k.storage.process_counts(1))["received_grants"]
    assert not observations(await k.storage.get_messages(2))
    assert not any(e["event_type"] == "FILE_SHARED" for e in events)
