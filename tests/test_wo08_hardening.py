"""WO08 regression and offline failure injection."""
import asyncio
import errno
import json
import os
import socket
import sqlite3
import ssl
import sys
from argparse import ArgumentParser
from contextlib import asynccontextmanager, closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import openai
import pytest

from mini_agent_os.config import KernelConfig, LLMConfig, PermissionPolicy, SandboxConfig
from mini_agent_os.drivers.llm import MockLLMDriver
from mini_agent_os.drivers.llm_network import diagnose
from mini_agent_os.drivers.openai_llm import OpenAICompatibleDriver
from mini_agent_os.drivers.storage import DatabaseLockedError, SQLiteStorage
from mini_agent_os.kernel.acb import ProcessStatus as S, SyscallRequest
from mini_agent_os.kernel.core import Kernel
from mini_agent_os.kernel.ports import LLMResponse
from mini_agent_os.kernel.syscall import SyscallGateway
from mini_agent_os.runtime import add_runtime_arguments, check_model
from mini_agent_os.shell.commands import ShellController
from mini_agent_os.syscalls.exec_py import ExecArgs, PythonSandbox
from mini_agent_os.syscalls.fs import FileSandbox
from mini_agent_os.syscalls.registry import register_tools
from mini_agent_os.web.app import create_app


FAKE_KEY = "sk-fake-test-credential"
PROXY = "http://admin:secret123@127.0.0.1:7890"
MASKED_PROXY = "http://***@127.0.0.1:7890"
NOISY_ERROR = f"Authorization: Bearer {FAKE_KEY}, proxy={PROXY}"
ENDPOINT = "https://provider.invalid"


def call(name, **args):
    return LLMResponse(request=SyscallRequest(syscall=name, args=args), tokens_used=10)


EXIT = call("sys_exit", result="done")


def status_error(status):
    request = httpx.Request("POST", ENDPOINT, headers={"Authorization": f"Bearer {FAKE_KEY}"})
    return openai.APIStatusError(NOISY_ERROR, response=httpx.Response(status, request=request),
                                 body={"message": NOISY_ERROR})


def connection_error(cause):
    error = openai.APIConnectionError(request=httpx.Request("POST", ENDPOINT))
    error.__cause__ = cause
    return error


@pytest.mark.parametrize("cause,category,retry", [
    (httpx.ProxyError(NOISY_ERROR), "PROXY_ERROR", True),
    (socket.gaierror(socket.EAI_NONAME, NOISY_ERROR), "DNS_ERROR", False),
    (socket.gaierror(socket.EAI_AGAIN, NOISY_ERROR), "DNS_ERROR", True),
    (ssl.SSLCertVerificationError(NOISY_ERROR), "TLS_CERT_ERROR", False),
    (ConnectionRefusedError(errno.ECONNREFUSED, NOISY_ERROR), "CONNECTION_REFUSED", True),
    (TimeoutError(NOISY_ERROR), "TIMEOUT", True),
    (ConnectionResetError(NOISY_ERROR), "UNKNOWN_NETWORK_ERROR", True),
])
def test_transport_classification_uses_causes_without_raw_text(cause, category, retry):
    diagnostic, retryable = diagnose(connection_error(cause), ENDPOINT, None)
    assert (diagnostic.category, retryable) == (category, retry)
    assert NOISY_ERROR not in diagnostic.model_dump_json()
    assert FAKE_KEY not in diagnostic.model_dump_json()


@pytest.mark.parametrize("status,category,retry", [
    (400, "UPSTREAM_HTTP_ERROR", False), (401, "AUTH_ERROR", False), (403, "AUTH_ERROR", False),
    (429, "RATE_LIMIT", True), (503, "UPSTREAM_HTTP_ERROR", True),
])
def test_http_status_diagnostics_ignore_error_body(status, category, retry):
    diagnostic, retryable = diagnose(status_error(status), ENDPOINT, MASKED_PROXY)
    assert (diagnostic.category, retryable) == (category, retry)
    assert FAKE_KEY not in diagnostic.model_dump_json()
    assert "secret123" not in diagnostic.model_dump_json()


def provider(side_effect=None, *, preflight=None, **settings):
    config = LLMConfig(api_key=FAKE_KEY, base_url=ENDPOINT + "/v1", model="offline-model",
                       proxy_url=PROXY, trust_env=False, **settings)
    create = AsyncMock(side_effect=side_effect)
    models = AsyncMock(side_effect=preflight)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
                             models=SimpleNamespace(list=models))
    return OpenAICompatibleDriver(config, client=client), create


def sdk_response():
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=EXIT.request.model_dump_json()))],
                           usage=SimpleNamespace(total_tokens=10))


async def test_retry_then_success_and_auth_error_never_retried(tmp_path, caplog):
    driver, create = provider([status_error(503), TimeoutError(NOISY_ERROR), sdk_response(), status_error(401)],
                              retry_base_delay_sec=0)
    async with running(tmp_path / "retry.db", driver) as k:
        pid = await k.submit("retry")
        await k.run_until_idle()
        assert (await k.storage.get_process(pid)).status == S.TERMINATED
        retries = [json.loads(e["detail_json"]) for e in await k.storage.get_events(pid) if e["event_type"] == "LLM_RETRY"]
        assert [e["next_attempt"] for e in retries] == [2, 3]
        assert [e["category"] for e in retries] == ["UPSTREAM_HTTP_ERROR", "TIMEOUT"]
        assert create.await_count == 3
        pid = await k.submit("auth")
        await k.run_until_idle()
        assert create.await_count == 4
        assert (await k.storage.get_process(pid)).error_reason == "LLM_ERROR:AUTH_ERROR"
        events = await k.storage.get_events(pid)
        assert not [e for e in events if e["event_type"] == "LLM_RETRY"]
        failure = next(json.loads(e["detail_json"]) for e in events if e["event_type"] == "ERROR")
        assert (failure["proxy_used"], failure["endpoint"]) == (MASKED_PROXY, ENDPOINT)
        published = caplog.text + json.dumps(events) + await ShellController(k).execute(f"logs {pid}")
        assert FAKE_KEY not in published and "secret123" not in published and "Authorization" not in published


async def test_kill_cancels_retry_backoff(tmp_path):
    driver, create = provider([status_error(503)], retry_base_delay_sec=4)
    async with running(tmp_path / "kill.db", driver) as k:
        backoff = asyncio.Event()
        k.on_event(lambda e: backoff.set() if e["event_type"] == "LLM_RETRY" else None)
        pid = await k.submit("kill")
        step = asyncio.create_task(k.step_once())
        try:
            await asyncio.wait_for(backoff.wait(), timeout=2)
            await asyncio.wait_for(k.kill(pid), timeout=1)
            assert (await step).error_reason == "USER_KILLED"
            assert create.await_count == 1
        finally:
            if not step.done():
                step.cancel()
                await asyncio.gather(step, return_exceptions=True)


async def test_proxy_options_and_client_close(monkeypatch):
    http_client = object()
    make_http = Mock()
    make_sdk = Mock()

    def configure_http(**kwargs):
        make_http(**kwargs)
        return http_client

    pool_closed = AsyncMock()
    client = SimpleNamespace(close=pool_closed)

    def configure_sdk(**kwargs):
        make_sdk(**kwargs)
        return client

    monkeypatch.setattr("mini_agent_os.drivers.openai_llm.httpx.AsyncClient", configure_http)
    monkeypatch.setattr("mini_agent_os.drivers.openai_llm.AsyncOpenAI", configure_sdk)
    options = LLMConfig(api_key=FAKE_KEY, base_url=ENDPOINT, model="offline-model",
                        proxy_url=PROXY, trust_env=False)
    driver = OpenAICompatibleDriver(options)
    make_http.assert_called_once_with(proxy=PROXY, trust_env=False, timeout=30.0)
    assert make_sdk.call_args.kwargs["http_client"] is http_client
    assert make_sdk.call_args.kwargs["max_retries"] == 0
    await driver.close()
    pool_closed.assert_awaited_once()


async def test_preflight_success_failure_strict_and_web(tmp_path, capsys):
    driver, create = provider(preflight=[object(), connection_error(httpx.ProxyError(NOISY_ERROR)),
                                         status_error(401)])
    report = await driver.check_connectivity()
    assert report.ok and report.category is None and report.latency_ms >= 0
    assert driver.client.models.list.await_args.kwargs["timeout"] == 5
    parser = ArgumentParser()
    add_runtime_arguments(parser)
    async with running(tmp_path / "preflight.db", driver) as k:
        failed = await check_model(k, parser.parse_args([]))
        assert not failed.ok and failed.category == "PROXY_ERROR"
        with pytest.raises(SystemExit, match="Strict"):
            await check_model(k, parser.parse_args(["--strict-preflight"]))
        assert await check_model(k, parser.parse_args(["--no-preflight"])) is None
        app = create_app(k, connectivity=failed)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as api:
                system = (await api.get("/api/system")).json()
                assert system["connectivity"] == failed.model_dump()
    assert create.await_count == 0
    output = capsys.readouterr().out + json.dumps(system)
    assert MASKED_PROXY in output and FAKE_KEY not in output and "secret123" not in output


@asynccontextmanager
async def running(path, driver, *, gateway=None):
    k = Kernel(SQLiteStorage(path), driver, KernelConfig(), gateway=gateway)
    try:
        await k.boot()
        yield k
    finally:
        await k.close()


async def test_permissions_reject_before_approval_and_survive_restart(tmp_path):
    path = tmp_path / "permissions.db"
    files = FileSandbox(SandboxConfig(workspace_root=tmp_path / "files"))
    driver = MockLLMDriver(scripts={
        1: [call("sys_exec_py", code="print('fixture')"),
            call("sys_spawn", goal="denied", permissions={"exec_python": True}),
            call("sys_spawn", goal="restricted", permissions={"ipc": False, "fs_read": False}),
            EXIT],
        2: [call("sys_wait_msg"), call("sys_read_file", path="fixture"), EXIT],
    })
    storage = SQLiteStorage(path)
    gateway = SyscallGateway(PermissionPolicy(require_l1_approval=True))
    register_tools(gateway, files, storage)
    kernel = Kernel(storage, driver, gateway=gateway)
    try:
        await kernel.boot()
        pid = await kernel.submit("parent", permissions={"exec_python": False})
        await kernel.run_until_idle()
        assert (await storage.get_process(pid)).status == S.WAITING_HUMAN
        assert json.loads((await storage.get_process(pid)).pending_syscall_json)["syscall"] == "sys_spawn"
        assert len(await storage.list_processes()) == 1
        await kernel.approve_syscall(pid)
        await kernel.run_until_idle()
        events = await storage.get_events(pid, 100)
        assert [e["summary"] for e in events if e["event_type"] == "APPROVAL_REQUIRED"] == ["sys_spawn"]
        assert any(e["summary"] == "sys_exec_py requires exec_python" for e in events)
        assert any(e["summary"] == "sys_spawn PRIVILEGE_ESCALATION_DENIED" for e in events)
        assert (await storage.get_process(2)).status == S.TERMINATED
        denied = [e["summary"] for e in await storage.get_events(2, 100) if e["event_type"] == "PERMISSION_DENIED"]
        assert denied == ["sys_wait_msg requires ipc", "sys_read_file requires fs_read"]
    finally:
        await kernel.close()
    async with running(path, driver) as k:
        child = await k.storage.get_process(2)
        assert child.parent_pid == 1
        assert not child.permissions.exec_python and not child.permissions.ipc and not child.permissions.fs_read
        assert child.permissions.fs_write and child.permissions.spawn


async def test_legacy_processes_default_to_full_permissions(tmp_path):
    path = tmp_path / "previous.db"
    async with running(path, MockLLMDriver()) as k:
        pid = await k.submit("retained")
        await k.run_until_idle()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("ALTER TABLE processes DROP COLUMN permissions_json")
        conn.commit()
    async with running(path, MockLLMDriver()) as k:
        p = await k.storage.get_process(pid)
        assert p.status == S.TERMINATED and p.goal == "retained"
        assert all(p.permissions.model_dump().values())


async def test_database_lock_released_and_memory_databases_independent(tmp_path):
    path = tmp_path / "single.db"
    second = Kernel(SQLiteStorage(path.parent / ".." / path.parent.name / path.name), MockLLMDriver())
    try:
        async with running(path, MockLLMDriver()) as first:
            with pytest.raises(DatabaseLockedError, match="already in use"):
                await second.boot()
            metadata = json.loads(path.with_suffix(".db.lock").read_text(encoding="ascii"))
            assert metadata["pid"] == os.getpid() and metadata["started_at"]
            await first.submit("only writer")
        await second.boot()
        assert (await second.storage.get_process(1)).goal == "only writer"
        assert path.with_suffix(".db.lock").is_file()
    finally:
        await second.close()
    async with running(":memory:", MockLLMDriver()) as left, running(":memory:", MockLLMDriver()) as right:
        await left.submit("left")
        assert not await right.storage.list_processes()


@pytest.mark.parametrize("module", ["mini_agent_os.shell", "mini_agent_os.web"])
async def test_second_entry_point_rejects_live_database_lock(tmp_path, module):
    path = tmp_path / "owned.db"
    async with running(path, MockLLMDriver()):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", module, "--mock", "--db", str(path),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
            assert proc.returncode == 2
            assert b"Database is already in use: owned.db.lock" in stderr
            assert b"Traceback" not in stderr
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.communicate()


class FakeProcess:
    def __init__(self, *, code=0, stderr=b"", blocked=False):
        self.returncode = None
        self.code = code
        self.stdin = Mock(drain=AsyncMock())
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_data(stderr)
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.done = asyncio.Event()
        if not blocked:
            self.done.set()

    async def wait(self):
        await self.done.wait()
        self.returncode = self.code
        return self.returncode

    def kill(self):
        self.code = -1
        self.done.set()


@pytest.mark.parametrize("mode", ["success", "timeout", "cancel", "missing", "daemon"])
async def test_docker_command_and_cleanup_offline(tmp_path, mode):
    files = FileSandbox(SandboxConfig(workspace_root=tmp_path, exec_backend="docker"))
    started = asyncio.Event()
    proc = FakeProcess(code=125 if mode == "daemon" else 0, blocked=mode in ("timeout", "cancel"),
                       stderr=b"docker: cannot connect to the daemon" if mode == "daemon" else b"")
    commands = []

    async def launch(*args, **kwargs):
        commands.append(args)
        if args[1] == "rm":
            return FakeProcess()
        if mode == "missing":
            raise FileNotFoundError("docker")
        started.set()
        return proc

    sandbox = PythonSandbox(files, create_process=launch)
    args = ExecArgs(code="print('fixture')", timeout_sec=1)
    if mode == "cancel":
        task = asyncio.create_task(sandbox.execute(7, args))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await sandbox.execute(7, args)
        if mode in ("missing", "daemon"):
            assert result == {"ok": False, "error": "SANDBOX_BACKEND_UNAVAILABLE"}
        else:
            assert result["timed_out"] == (mode == "timeout")
    run = commands[0]
    assert run[:2] == ("docker", "run")
    expected = {"--network": "none", "--memory": "256m", "--cpus": "1.0", "--pids-limit": "64",
                "-v": f"{files.workspace(7)}:/workspace", "--pull": "never", "-w": "/workspace"}
    assert all(run[run.index(flag) + 1] == value for flag, value in expected.items())
    assert args.code not in run
    if mode in ("timeout", "cancel"):
        assert commands[1:] == [("docker", "rm", "-f", run[run.index("--name") + 1])]
    else:
        assert len(commands) == 1
    if mode == "success":
        proc.stdin.write.assert_called_once_with(args.code.encode())
