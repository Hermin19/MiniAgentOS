import asyncio
import json
import os
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from mini_agent_os.config import LLMConfig, PermissionPolicy, SandboxConfig
from mini_agent_os.drivers.llm import LLMResponse, MockLLMDriver
from mini_agent_os.drivers.openai_llm import OpenAICompatibleDriver, parse_syscall
from mini_agent_os.drivers.storage import SQLiteStorage
from mini_agent_os.kernel.acb import InvalidStateTransitionError, ProcessStatus as S, SyscallRequest
from mini_agent_os.kernel.core import Kernel
from mini_agent_os.kernel.syscall import PermissionLevel, SyscallArgs, SyscallGateway, SyscallSpec
from mini_agent_os.syscalls.exec_py import ExecArgs, PythonSandbox
from mini_agent_os.syscalls.fs import FileSandbox


def response(name="sys_noop", **args):
    return LLMResponse(request=SyscallRequest(syscall=name, args=args), tokens_used=10)


EXIT = response("sys_exit", result="done")


@pytest.fixture
def tools(tmp_path):
    files = FileSandbox(SandboxConfig(workspace_root=tmp_path / "workspaces"))
    gateway = SyscallGateway()
    files.register(gateway)
    python = PythonSandbox(files)
    python.register(gateway)
    return files, python, gateway


@pytest.fixture
async def make_kernel(tmp_path, tools):
    kernels = []

    async def create(script=None, driver=None, gateway=None):
        kernel = Kernel(SQLiteStorage(tmp_path / "kernel.db"),
                        driver or MockLLMDriver(default_script=script or [EXIT]),
                        gateway=gateway or tools[2])
        kernels.append(kernel)
        await kernel.boot()
        return kernel

    yield create
    for kernel in reversed(kernels):
        await kernel.close()


async def invoke(gateway, name, pid=1, approved=False, **args):
    call = gateway.prepare(SyscallRequest(syscall=name, args=args))
    return await gateway.execute(pid, call, approved=approved)


def observations(messages):
    found = []
    for message in messages:
        if message["role"] != "user":
            continue
        try:
            data = json.loads(message["content"])
        except ValueError:
            continue
        if isinstance(data, dict) and "kernel_observation" in data:
            found.append(data["kernel_observation"])
    return found


async def test_file_round_trip_and_pid_isolation(tools):
    files, _, gateway = tools
    assert (await invoke(gateway, "sys_write_file", path="nested/hello.txt", content="hello 世界"))["ok"]
    assert (await invoke(gateway, "sys_read_file", path="nested/hello.txt"))["content"] == "hello 世界"
    assert (await invoke(gateway, "sys_list_dir", path="nested"))["entries"] == ["hello.txt"]
    assert (await invoke(gateway, "sys_read_file", pid=2, path="nested/hello.txt"))["error"] == "File Not Found"
    with pytest.raises(PermissionError):
        await invoke(gateway, "sys_delete_file", path="nested/hello.txt")
    assert (await invoke(gateway, "sys_delete_file", path="nested/hello.txt", approved=True))["deleted"]
    assert not (files.workspace(1) / "nested/hello.txt").exists()


@pytest.mark.parametrize("path", [
    "../secret.txt", r"..\secret.txt", r"C:\Windows\System32\drivers\etc\hosts", "C:foo",
    r"\\localhost\c$", r"\\server\share\file.txt", "/etc/passwd", r"\Windows\hosts",
    "../pid_2/private.txt", "nested/../../pid_2/private.txt", "nested/../hello.txt",
    "hello.txt:secret", "CON", "NUL.txt", "file. ", "a\x00b", r"\\?\C:\secret.txt",
])
async def test_file_path_escape_is_denied(tools, path):
    _, _, gateway = tools
    result = await invoke(gateway, "sys_read_file", path=path)
    assert result["ok"] is False and result["error"] == "Permission Denied"


@pytest.mark.parametrize("operation,args", [
    ("sys_read_file", {}), ("sys_write_file", {"content": "overwrite"}),
    ("sys_delete_file", {}), ("sys_list_dir", {}),
])
async def test_all_file_operations_reject_traversal(tools, operation, args):
    result = await invoke(tools[2], operation, path="../pid_2/secret", approved=True, **args)
    assert result["error"] == "Permission Denied"


async def test_read_and_directory_outputs_are_bounded(tmp_path):
    files = FileSandbox(SandboxConfig(workspace_root=tmp_path, max_read_bytes=16, max_dir_entries=2))
    gateway = SyscallGateway()
    files.register(gateway)
    for name in ["a", "b", "c"]:
        await invoke(gateway, "sys_write_file", path=name, content="x" * 50)
    result = await invoke(gateway, "sys_read_file", path="a")
    assert result["content"] == "x" * 16 and result["truncated"]
    result = await invoke(gateway, "sys_list_dir")
    assert len(result["entries"]) == 2 and result["truncated"]


def create_directory_link(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        # Directory junctions do not require Windows symlink privileges.
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        assert result.returncode == 0


async def test_symlink_or_junction_escape_is_denied(tools, tmp_path):
    files, _, gateway = tools
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("private")
    create_directory_link(files.workspace(1) / "linked", outside)
    assert (await invoke(gateway, "sys_read_file", path="linked/secret.txt"))["error"] == "Permission Denied"
    create_directory_link(files.base / "pid_2", outside)
    assert (await invoke(gateway, "sys_read_file", pid=2, path="secret.txt"))["error"] == "Permission Denied"


async def test_python_cwd_environment_and_unicode_output(tools, monkeypatch):
    files, python, _ = tools
    for name in ["OPENAI_API_KEY", "DEEPSEEK_API_KEY", "LLM_API_KEY", "UNRELATED_SECRET"]:
        monkeypatch.setenv(name, "offline-test-secret")
    result = await python.execute(1, ExecArgs(code=(
        "import os,json; from pathlib import Path; "
        "Path('created.txt').write_text('hello', encoding='utf-8'); "
        "print(Path('created.txt').read_text()); "
        "print('你好'); "
        "print(json.dumps([os.environ.get(n) for n in "
        "['OPENAI_API_KEY','DEEPSEEK_API_KEY','LLM_API_KEY','UNRELATED_SECRET']]))"
    )))
    assert result["exit_code"] == 0 and not result["timed_out"]
    assert "hello" in result["stdout"] and "你好" in result["stdout"]
    assert "[null, null, null, null]" in result["stdout"]
    assert (files.workspace(1) / "created.txt").read_text() == "hello"


async def test_python_timeout(tools):
    start = time.monotonic()
    result = await tools[1].execute(1, ExecArgs(code="import time; time.sleep(30)", timeout_sec=1))
    assert result["timed_out"] and result["exit_code"] != 0
    assert 0.9 <= time.monotonic() - start < 3.0


async def test_python_output_is_bounded_and_nonzero_exit_is_reported(tools):
    result = await tools[1].execute(1, ExecArgs(code="import sys; print('x'*1000000); print('e'*1000000,file=sys.stderr); sys.exit(7)"))
    assert result["exit_code"] == 7
    assert len(result["stdout"]) == len(result["stderr"]) == 4000
    assert not result["timed_out"]


@pytest.mark.parametrize("timeout", [0, 31, True, 1.5])
def test_python_timeout_hard_limit(timeout):
    with pytest.raises(ValidationError):
        ExecArgs(code="pass", timeout_sec=timeout)


@pytest.mark.skipif(os.name != "nt", reason="Windows taskkill process tree contract")
async def test_windows_timeout_kills_child_process_tree(tools):
    files, python, _ = tools
    child_code = "import time; from pathlib import Path; time.sleep(2); Path('orphan.txt').write_text('bad')"
    code = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{child_code!r}]); time.sleep(30)"
    result = await python.execute(1, ExecArgs(code=code, timeout_sec=1))
    assert result["timed_out"]
    await asyncio.sleep(1.3)
    assert not (files.workspace(1) / "orphan.txt").exists()


@pytest.mark.parametrize("name,args", [
    ("sys_delete_file", {"path": "target.txt"}),
    ("sys_exec_py", {"code": "from pathlib import Path; Path('executed.txt').write_text('yes'); print('executed')"}),
])
@pytest.mark.parametrize("approve", [True, False])
@pytest.mark.parametrize("restart", [True, False])
async def test_permission_approval_rejection_and_restart(make_kernel, tools, name, args, approve, restart):
    files = tools[0]
    script = [response(name, **args), EXIT]
    kernel = await make_kernel(script)
    pid = await kernel.submit("permission test")
    target = files.workspace(pid) / "target.txt"
    target.write_text("keep until approved")
    marker = files.workspace(pid) / "executed.txt"
    await kernel.run_until_idle()
    before = await kernel.storage.get_process(pid)
    assert before.status == S.WAITING_HUMAN and before.step_count == 1 and before.token_used == 10
    assert target.exists() and not marker.exists()
    with pytest.raises(InvalidStateTransitionError):
        await kernel.resume_human(pid, "cannot bypass approval")
    if restart:
        await kernel.close()
        kernel = await make_kernel(script)
        assert await kernel.storage.get_process(pid) == before
    if approve:
        await kernel.approve_syscall(pid)
    else:
        await kernel.reject_syscall(pid, "not now")
    after = await kernel.storage.get_process(pid)
    assert after.status == S.READY and after.pending_syscall_json is None
    assert after.step_count == 1 and after.token_used == 10  # approval is not another model step
    obs = observations(await kernel.storage.get_messages(pid))[-1]
    if approve:
        assert obs["ok"]
        if name == "sys_delete_file":
            assert not target.exists()
        else:
            assert marker.exists() and obs["stdout"].strip() == "executed"
    else:
        assert obs["error"] == "SYSCALL_REJECTED" and obs["reason"] == "not now"
        assert target.exists() and not marker.exists()
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(pid)).status == S.TERMINATED


async def test_human_question_and_permission_waits_are_distinct(make_kernel):
    kernel = await make_kernel([response("sys_ask_human", question="Name?"), EXIT])
    pid = await kernel.submit("ask")
    await kernel.run_until_idle()
    for action in [kernel.approve_syscall, kernel.reject_syscall]:
        with pytest.raises(InvalidStateTransitionError):
            await action(pid)
    await kernel.resume_human(pid, "Ada")
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(pid)).status == S.TERMINATED


async def test_invalid_tool_arguments_do_not_reach_approval_or_execution(make_kernel, tools):
    kernel = await make_kernel([response("sys_exec_py", code="raise RuntimeError()", timeout_sec=31), EXIT])
    pid = await kernel.submit("invalid execution request")
    first = await kernel.step_once()
    assert first.status == S.READY and first.pending_syscall_json is None
    assert observations(await kernel.storage.get_messages(pid))[-1]["error"] == "UNKNOWN_SYSCALL_OR_INVALID_ARGS"
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(pid)).status == S.TERMINATED


async def test_concurrent_approval_executes_once(make_kernel, tools):
    release, entered = asyncio.Event(), asyncio.Event()
    executions = []

    async def slow(pid, args):
        executions.append(pid)
        entered.set()
        await release.wait()
        return {"finished": True}

    tools[2].register(SyscallSpec("test_approval", SyscallArgs, PermissionLevel.L2, slow))
    kernel = await make_kernel([response("test_approval"), EXIT])
    pid = await kernel.submit("once")
    await kernel.run_until_idle()
    approving = asyncio.create_task(kernel.approve_syscall(pid))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        with pytest.raises(InvalidStateTransitionError):
            await kernel.approve_syscall(pid)
        with pytest.raises(InvalidStateTransitionError):
            await kernel.reject_syscall(pid)
    finally:
        release.set()
        await approving
    await kernel.run_until_idle()
    assert executions == [pid]


async def test_cancelling_python_execution_cleans_up_process(tools):
    files, python, _ = tools
    root = files.workspace(1)
    task = asyncio.create_task(python.execute(1, ExecArgs(code=(
        "import time; from pathlib import Path; Path('started').write_text('yes'); "
        "time.sleep(1.5); Path('after_cancel').write_text('bad'); time.sleep(30)"
    ))))
    try:
        async def wait_until_started():
            while not (root / "started").exists():
                await asyncio.sleep(0.01)
        await asyncio.wait_for(wait_until_started(), timeout=3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.sleep(1.6)
    assert not (root / "after_cancel").exists()


async def test_l1_policy_can_require_approval(make_kernel, tools):
    gateway = SyscallGateway(PermissionPolicy(require_l1_approval=True))
    tools[0].register(gateway)
    kernel = await make_kernel([response("sys_write_file", path="x", content="data"), EXIT], gateway=gateway)
    pid = await kernel.submit("controlled write")
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(pid)).status == S.WAITING_HUMAN
    assert not (tools[0].workspace(pid) / "x").exists()
    await kernel.approve_syscall(pid)
    await kernel.run_until_idle()
    assert (tools[0].workspace(pid) / "x").read_text() == "data"


async def test_io_yields_to_other_ready_processes(make_kernel, tools):
    release = asyncio.Event()

    async def slow(pid, args):
        await release.wait()
        return {"completed": True}

    tools[2].register(SyscallSpec("test_slow", SyscallArgs, PermissionLevel.L0, slow))
    driver = MockLLMDriver(scripts={1: [response("test_slow"), EXIT], 2: [EXIT]})
    kernel = await make_kernel(driver=driver)
    slow_pid = await kernel.submit("slow io")
    fast_pid = await kernel.submit("fast peer")
    try:
        assert (await kernel.step_once()).status == S.WAITING_IO
        persisted = await kernel.storage.get_process(slow_pid)
        assert persisted.status == S.WAITING_IO and persisted.pending_syscall_json
        assert (await kernel.step_once()).pid == fast_pid
        assert (await kernel.storage.get_process(fast_pid)).status == S.TERMINATED
    finally:
        release.set()
    await kernel.run_until_idle()
    assert (await kernel.storage.get_process(slow_pid)).status == S.TERMINATED


async def test_interrupted_io_injects_observation_without_replaying(make_kernel, tools):
    script = [response("sys_write_file", path="do_not_replay.txt", content="side effect"), EXIT]
    kernel = await make_kernel(script)
    pid = await kernel.submit("crash recovery")
    acb = await kernel.storage.get_process(pid)
    acb = acb.transition(S.RUNNING).transition(S.WAITING_IO, step_count=1, token_used=10,
                                             pending_syscall_json=script[0].request.model_dump_json())
    await kernel.storage.checkpoint(acb)
    await kernel.close()
    kernel = await make_kernel(script)
    acb = await kernel.storage.get_process(pid)
    assert acb.status == S.READY and acb.pending_syscall_json is None
    obs = observations(await kernel.storage.get_messages(pid))
    assert len(obs) == 1 and obs[0]["error"] == "IO_INTERRUPTED" and obs[0]["outcome_uncertain"]
    await kernel.boot()
    assert len(observations(await kernel.storage.get_messages(pid))) == 1
    await kernel.run_until_idle()
    assert not (tools[0].workspace(pid) / "do_not_replay.txt").exists()


def sdk_response(content, tokens=12):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
                           usage=None if tokens is None else SimpleNamespace(total_tokens=tokens))


def mocked_driver(contents, mode="json_object"):
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=AsyncMock(side_effect=contents))))
    config = LLMConfig(base_url="http://localhost:8000/v1", api_key="offline-placeholder", model="test", json_mode=mode)
    return OpenAICompatibleDriver(config, client=client), client


@pytest.mark.parametrize("content", [
    '{"syscall":"sys_exit","args":{"result":"done"}}',
    '```json\n{"thought":"","syscall":"sys_exit","args":{"result":"done"}}\n```',
    'Action follows: {"syscall":"sys_exit","args":{"result":"done"}} End.',
])
async def test_openai_driver_extracts_json_and_usage(tools, content):
    driver, _ = mocked_driver([sdk_response(content, 123)])
    result = await driver.step([], tools[2].available_syscalls())
    assert result.request.syscall == "sys_exit" and result.tokens_used == 123 and not result.tokens_estimated


@pytest.mark.parametrize("mode", ["json_object", "json_schema", "prompt_only"])
async def test_openai_request_modes(tools, mode):
    driver, client = mocked_driver([sdk_response(EXIT.request.model_dump_json())], mode)
    await driver.step([], tools[2].available_syscalls())
    kwargs = client.chat.completions.create.call_args.kwargs
    assert kwargs["timeout"] == 30 and kwargs["model"] == "test"
    if mode == "prompt_only":
        assert "response_format" not in kwargs
    else:
        assert kwargs["response_format"]["type"] == mode
    if mode == "json_schema":
        schema = kwargs["response_format"]["json_schema"]["schema"]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == {"thought", "syscall", "args"}
        assert "anyOf" in schema["properties"]["args"]


async def test_bad_json_is_accounted_and_corrected_next_step(make_kernel):
    driver, client = mocked_driver([sdk_response("not JSON at all", 17), sdk_response(EXIT.request.model_dump_json(), 23)])
    kernel = await make_kernel(driver=driver)
    pid = await kernel.submit("self-correct")
    first = await kernel.step_once()
    assert first.status == S.READY and first.step_count == 1 and first.token_used == 17
    await kernel.run_until_idle()
    final = await kernel.storage.get_process(pid)
    assert final.status == S.TERMINATED and final.step_count == 2 and final.token_used == 40
    context = client.chat.completions.create.call_args_list[1].kwargs["messages"]
    assert any("INVALID_SYSCALL_JSON" in m["content"] for m in context)


async def test_missing_usage_estimate_is_marked(tools, caplog):
    driver, _ = mocked_driver([sdk_response(EXIT.request.model_dump_json(), None)])
    result = await driver.step([{"role": "user", "content": "你好"}], tools[2].available_syscalls())
    assert result.tokens_estimated and result.tokens_used > 0
    assert "usage missing" in caplog.text


@pytest.mark.parametrize("content", [
    "garbage", "{}", '{"syscall":3,"args":{}}', '{"syscall":"sys_exit","args":[]}',
    '{broken {"syscall":"sys_exit","args":{"result":"hidden"}}',
    '{"syscall":"sys_noop","args":{}} {"syscall":"sys_exit","args":{}}',
    '{"syscall":"sys_noop","syscall":"sys_exit","args":{}}',
    '{"syscall":"sys_noop","args":{"x":NaN}}',
])
def test_parser_rejects_malformed_or_ambiguous_output(content):
    with pytest.raises(ValueError):
        parse_syscall(content)
