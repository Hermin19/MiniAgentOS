"""Offline HTTP and streaming acceptance. The SSE test uses real localhost sockets."""
import argparse
import asyncio
import json
import socket
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn

from mini_agent_os.drivers.llm import LLMResponse, MockLLMDriver
from mini_agent_os.kernel.acb import SyscallRequest
from mini_agent_os.runtime import add_runtime_arguments, build_kernel
from mini_agent_os.web.app import create_app, event_stream


def runtime(tmp_path, team=False):
    parser = argparse.ArgumentParser()
    add_runtime_arguments(parser)
    args = parser.parse_args(["--mock", "--db", str(tmp_path / "web.db"),
                              "--workspace", str(tmp_path / "files")] + (["--team"] if team else []))
    kernel = build_kernel(args)
    if isinstance(kernel.llm_driver, MockLLMDriver):
        kernel.llm_driver.delay = 0.01
    return kernel, create_app(kernel, workspace_root=args.workspace)


@asynccontextmanager
async def client_for(app):
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1", trust_env=False) as client:
            yield client


async def wait_for(client, pid, status):
    async def poll():
        while True:
            response = await client.get(f"/api/processes/{pid}")
            response.raise_for_status()
            body = response.json()
            if body["status"] == status:
                return body
            assert body["status"] not in ("TERMINATED", "KILLED"), body["error_reason"]
            await asyncio.sleep(0.025)
    return await asyncio.wait_for(poll(), 8)


async def test_console_and_overview(tmp_path):
    kernel, app = runtime(tmp_path)
    async with client_for(app) as client:
        home = await client.get("/")
        assert home.status_code == 200 and "MiniAgentOS Console" in home.text
        assert "https://" not in home.text
        for path in ("style.css", "app.js", "idle.svg", "mark.svg"):
            assert (await client.get("/static/" + path)).status_code == 200
        system = (await client.get("/api/system")).json()
        assert system["mode"] == "mock" and system["running"]
        assert system["db_path"] == str(tmp_path / "web.db")
        assert system["workspace_root"] == str(tmp_path / "files")
        assert system["total_tokens"] == sum(system["counts"].values()) == 0
        submitted = await client.post("/api/processes", json={"goal": "离线演示"})
        assert submitted.status_code == 201
        p = submitted.json()
        assert (p["pid"], p["goal"], p["priority"], p["token_budget"], p["max_steps"]) == (
            1, "离线演示", 5, 5000, 20)
        await wait_for(client, 1, "WAITING_HUMAN")
        rows = (await client.get("/api/processes?active_only=true")).json()
        assert len(rows) == 1
        assert {"pid", "parent_pid", "goal", "status", "priority", "step_count", "max_steps",
                "token_used", "token_budget", "pending_syscall", "result", "error_reason", "updated_at"} <= rows[0].keys()
        assert rows[0]["pending_syscall"]["syscall"] == "sys_exec_py"
        assert "pending_syscall_json" not in rows[0]
        system = (await client.get("/api/system")).json()
        assert system["counts"]["WAITING_HUMAN"] == 1 and system["total_tokens"] == 200
    assert app.state.runner.done()
    with pytest.raises(RuntimeError, match="not open"):
        await kernel.storage.list_processes()


@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_permission_restart_reply_and_conflicts(tmp_path, decision):
    _, app = runtime(tmp_path)
    url = "/api/processes/1"
    async with client_for(app) as client:
        await client.post("/api/processes", json={"goal": "persist", "priority": 3, "max_steps": 7})
        waiting = await wait_for(client, 1, "WAITING_HUMAN")
        assert "print(" in waiting["pending_syscall"]["args"]["code"]
        assert (await client.post(url + "/reply", json={"text": "bypass"})).status_code == 409
    kernel, app = runtime(tmp_path)
    async with client_for(app) as client:
        assert (await client.get(url)).json() == waiting
        headers = {"If-Match": '"' + waiting["updated_at"] + '"'}
        response = await client.post(url + "/" + decision, headers=headers,
                                     json={"reason": "skip"} if decision == "reject" else {})
        assert response.status_code == 200
        if decision == "approve":
            assert response.json()["status"] == "WAITING_IO"
        second = await wait_for(client, 1, "WAITING_HUMAN")
        assert second["pending_syscall"]["syscall"] == "sys_ask_human"
        assert (await client.post(url + "/approve")).status_code == 409
        assert (await client.post(url + "/reject", json={})).status_code == 409
        assert (await client.post(url + "/reply", headers=headers, json={"text": "stale"})).status_code == 409
        assert (await client.post(url + "/reply", json={"text": "确认"})).status_code == 200
        done = await wait_for(client, 1, "TERMINATED")
        assert done["result"] == "Mock demo complete" and done["pending_syscall"] is None
        assert [e["id"] for e in done["events"]] == sorted(e["id"] for e in done["events"])
        kinds = [event["event_type"] for event in done["events"]]
        assert kinds[-1] == "EXIT" and "HUMAN_REPLY" in kinds
        assert ("APPROVED" if decision == "approve" else "REJECTED") in kinds
        messages = await kernel.storage.get_messages(1)
        observations = [json.loads(m["content"])["kernel_observation"] for m in messages
                        if m["role"] == "user" and m["content"].startswith('{"kernel_observation"')]
        outcome = next(o for o in observations if o.get("syscall") == "sys_exec_py")
        if decision == "approve":
            assert outcome["exit_code"] == 0 and outcome["stdout"].strip() == "Hello from MiniAgentOS"
        else:
            assert outcome["error"] == "SYSCALL_REJECTED" and outcome["reason"] == "skip"
        assert any(m["content"] == "确认" for m in messages)
        assert (await client.get("/api/processes?active_only=true")).json() == []
        for action in ("kill", "approve", "reject", "reply"):
            data = {"text": "again"} if action == "reply" else {}
            assert (await client.post(url + "/" + action, json=data)).status_code == 409


async def test_bad_requests_missing_pid_and_foreign_origin(tmp_path):
    _, app = runtime(tmp_path)
    async with client_for(app) as client:
        assert (await client.get("/api/processes/999")).status_code == 404
        for action in ("kill", "approve", "reject", "reply"):
            body = {"text": "no"} if action == "reply" else {}
            assert (await client.post("/api/processes/999/" + action, json=body)).status_code == 404
        for bad in ({"goal": " "}, {"goal": "x", "priority": -1}, {"goal": "x", "max_steps": True},
                    {"goal": "x", "token_budget": 2**64}, {"goal": "x", "parent_pid": 2}):
            assert (await client.post("/api/processes", json=bad)).status_code == 422
        forbidden = await client.post("/api/processes", json={"goal": "outside"}, headers={"Origin": "https://other.invalid"})
        assert forbidden.status_code == 403
        assert (await client.get("/api/processes")).json() == []


async def test_live_configuration_is_not_exposed(tmp_path, monkeypatch):
    for name in ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_JSON_MODE"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text("LLM_BASE_URL=http://127.0.0.1:9000/v1\nLLM_MODEL=test\nLLM_API_KEY=offline-placeholder\n")
    parser = argparse.ArgumentParser()
    add_runtime_arguments(parser)
    args = parser.parse_args(["--env-file", str(env), "--db", str(tmp_path / "live.db")])
    kernel = build_kernel(args)
    async with client_for(create_app(kernel)) as client:
        response = await client.get("/api/system")
        assert response.json()["mode"] == "live" and "offline-placeholder" not in response.text
        names = {spec["name"] for spec in kernel.gateway.available_syscalls()}
        assert {"sys_read_file", "sys_exec_py", "sys_spawn", "sys_recall_memory"} <= names


async def test_nonblocking_approve_and_kill(tmp_path):
    kernel, app = runtime(tmp_path)
    kernel.llm_driver.default_script = [LLMResponse(request=SyscallRequest(
        syscall="sys_exec_py", args={"code": "import time; time.sleep(20)", "timeout_sec": 25}), tokens_used=1)]
    async with client_for(app) as client:
        await client.post("/api/processes", json={"goal": "long job"})
        await wait_for(client, 1, "WAITING_HUMAN")
        response = await asyncio.wait_for(client.post("/api/processes/1/approve"), 2)
        assert response.json()["status"] == "WAITING_IO"
        killed = await asyncio.wait_for(client.post("/api/processes/1/kill"), 4)
        assert killed.json()["error_reason"] == "USER_KILLED"
        assert (await client.post("/api/processes/1/kill")).status_code == 409
        assert (await client.get("/api/system")).json()["counts"]["KILLED"] == 1


async def test_team_children_mail_and_pages(tmp_path):
    _, app = runtime(tmp_path, team=True)
    async with client_for(app) as client:
        assert (await client.get("/api/system")).json()["mode"] == "mock-team"
        await client.post("/api/processes", json={"goal": "team demo"})

        async def unread():
            while True:
                parent = (await client.get("/api/processes/1")).json()
                if parent["unread_ipc_count"] == 2:
                    return
                await asyncio.sleep(0.04)

        await asyncio.wait_for(unread(), 6)
        result = await wait_for(client, 1, "TERMINATED")
        assert result["result"] == "north complete, south complete"
        assert result["memory_pages_count"] > 0 and result["unread_ipc_count"] == 0
        assert {e["event_type"] for e in result["events"]} >= {"MEMORY_PAGE_OUT", "MEMORY_PAGE_IN", "IPC_READ"}
        assert [p["pid"] for p in result["children"]] == [2, 3]
        for child in result["children"]:
            body = (await client.get("/api/processes/" + str(child["pid"]))).json()
            assert body["parent_pid"] == 1 and body["children"] == []
            assert "IPC_SEND" in [e["event_type"] for e in body["events"]]
        assert (await client.get("/api/system")).json()["total_tokens"] == 1100


async def test_sse_independent_readers_and_disconnect(tmp_path):
    kernel, app = runtime(tmp_path)
    listeners = set()
    subscribe = kernel.on_event

    def track(listener):
        listeners.add(listener)
        remove = subscribe(listener)

        def detach():
            listeners.remove(listener)
            remove()

        return detach

    kernel.on_event = track

    async def received(response):
        assert response.headers["content-type"].startswith("text/event-stream")
        events = []
        async for line in response.aiter_lines():
            if line.startswith("data: "):
                event = json.loads(line[6:])
                assert event["pid"] == 1
                events.append(event["event_type"])
                if event["event_type"] == "APPROVAL_REQUIRED":
                    return events

    async def until(predicate):
        while not predicate():
            await asyncio.sleep(0.01)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, timeout_graceful_shutdown=1))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            await asyncio.wait_for(until(lambda: server.started), 4)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                async with client.stream("GET", "/api/events/stream") as first:
                    async with client.stream("GET", "/api/events/stream") as second:
                        await asyncio.wait_for(until(lambda: len(listeners) == 2), 2)
                        await client.post("/api/processes", json={"goal": "event stream"})
                        a, b = await asyncio.wait_for(asyncio.gather(received(first), received(second)), 4)
                        assert a == b and a[0] == "SUBMIT" and a[-1] == "APPROVAL_REQUIRED"
                    await asyncio.wait_for(until(lambda: len(listeners) == 1), 2)
                await asyncio.wait_for(until(lambda: not listeners), 2)
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 5)


async def test_slow_subscriber_keeps_newest_and_gets_heartbeat(tmp_path, monkeypatch):
    kernel, _ = runtime(tmp_path)
    callbacks = []
    monkeypatch.setattr("mini_agent_os.web.app.KEEPALIVE_SECONDS", 0.02)
    def subscribe(callback):
        callbacks.append(callback)
        return callbacks.clear
    kernel.on_event = subscribe
    stream = event_stream(kernel)
    try:
        assert await anext(stream) == ": connected\n\n"
        for i in range(230):
            callbacks[0]({"sequence": i})
        for i in range(30, 230):
            assert json.loads((await anext(stream))[6:])["sequence"] == i
        assert await anext(stream) == ": keepalive\n\n"
    finally:
        await stream.aclose()
    assert not callbacks
