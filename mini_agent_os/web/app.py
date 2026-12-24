"""HTTP adapter for a single kernel. All state transitions belong to the kernel."""
import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from mini_agent_os.kernel.acb import ACB, InvalidStateTransitionError, ProcessPermissions, ProcessStatus as S
from mini_agent_os.kernel.core import Kernel
from mini_agent_os.kernel.ports import ConnectivityReport
from mini_agent_os.runtime import close_driver, runtime_mode

STATIC = Path(__file__).with_name("static")
PID = Annotated[int, PathParam(gt=0, lt=2**63)]
KEEPALIVE_SECONDS = 15


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Submit(Input):
    goal: str = Field(min_length=1)
    priority: int = Field(default=5, ge=0, lt=2**63)
    token_budget: int = Field(default=5000, ge=0, lt=2**63)
    max_steps: int = Field(default=20, ge=0, lt=2**63)
    permissions: ProcessPermissions = Field(default_factory=ProcessPermissions)


class Reject(Input):
    reason: str = ""


class Reply(Input):
    text: str = Field(min_length=1)


def process_view(process: ACB) -> dict:
    data = process.model_dump(mode="json")
    raw = data.pop("pending_syscall_json")
    data["pending_syscall"] = json.loads(raw) if raw else None
    return data


async def event_stream(kernel: Kernel):
    """Each HTTP stream owns its subscription, including cancellation cleanup."""
    queue = asyncio.Queue(maxsize=200)

    def enqueue(event: dict) -> None:
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(event)

    unsubscribe = kernel.on_event(enqueue)
    try:
        yield ": connected\n\n"
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=KEEPALIVE_SECONDS)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
            else:
                yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
    finally:
        unsubscribe()


async def same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if request.method == "POST" and origin and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "Cross-origin control requests are disabled")


def create_app(kernel: Kernel, *, workspace_root: str | Path = "workspaces",
               connectivity: ConnectivityReport | None = None, close_on_shutdown: bool = True) -> FastAPI:
    actions = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            await kernel.boot()
            runner = asyncio.create_task(kernel.run(), name="mini-agent-kernel")
            app.state.runner = runner
            try:
                yield
            finally:
                kernel.stop()
                await runner
        finally:
            if close_on_shutdown:
                try:
                    await kernel.close()
                finally:
                    await close_driver(kernel)

    app = FastAPI(lifespan=lifespan, dependencies=[Depends(same_origin)],
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.exception_handler(KeyError)
    async def missing(request: Request, exc: KeyError):
        return JSONResponse({"detail": "Process not found"}, status_code=404)

    @app.exception_handler(InvalidStateTransitionError)
    async def conflict(request: Request, exc: InvalidStateTransitionError):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html", headers={
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
            "Cache-Control": "no-cache",
        })

    @app.get("/api/system")
    async def system():
        rows = await kernel.storage.list_processes()
        counts = {status.value: 0 for status in S}
        for p in rows:
            counts[p.status.value] += 1
        return {
            "mode": runtime_mode(kernel),
            "db_path": str(getattr(kernel.storage, "path", kernel.config.database_path)),
            "workspace_root": str(Path(workspace_root).resolve()),
            "counts": counts,
            "total_tokens": sum(p.token_used for p in rows),
            "max_concurrent_llm": kernel.config.scheduler.max_concurrent_llm,
            "shared_tree_budget": kernel.config.scheduler.shared_tree_budget,
            "connectivity": connectivity.model_dump() if connectivity else None,
            "running": not app.state.runner.done(),
        }

    @app.get("/api/processes")
    async def processes(active_only: bool = False):
        return [process_view(p) for p in await kernel.storage.list_processes()
                if not active_only or p.status not in (S.KILLED, S.TERMINATED)]

    @app.post("/api/processes", status_code=201)
    async def submit(body: Submit):
        if app.state.runner.done():
            raise HTTPException(503, "Kernel stopped")
        pid = await kernel.submit(**body.model_dump())
        return process_view(await kernel.storage.get_process(pid))

    @app.get("/api/processes/{pid}")
    async def detail(pid: PID):
        process = await kernel.storage.get_process(pid)
        counts = await kernel.storage.process_counts(pid)
        rows = await kernel.storage.list_processes()
        children = [process_view(p) for p in rows if p.parent_pid == pid]
        root = next(p for p in rows if p.pid == process.root_pid)
        used = sum(p.token_used for p in rows if p.root_pid == root.pid)
        return dict(process_view(process), children=children, tree_token_used=used, tree_token_budget=root.token_budget,
                    events=await kernel.storage.get_events(pid, limit=50),
                    received_grants=counts["received_grants"],
                    memory_pages_count=counts["memory_pages"], unread_ipc_count=counts["unread_ipc"])

    async def control(pid: int, request: Request, action, *args, **kwargs):
        # A second tab must not approve the next operation using a stale review.
        async with actions:
            current = await kernel.storage.get_process(pid)
            expected = request.headers.get("if-match")
            if expected and expected != f'"{current.updated_at}"':
                raise HTTPException(409, "Process changed. Review the current request.")
            result = await action(pid, *args, **kwargs)
            data = process_view(await kernel.storage.get_process(pid))
            if isinstance(result, list):
                data["killed_pids"] = result
            return data

    @app.post("/api/processes/{pid}/approve")
    async def approve(pid: PID, request: Request):
        return await control(pid, request, kernel.approve_syscall, wait=False)

    @app.post("/api/processes/{pid}/reject")
    async def reject(pid: PID, request: Request, body: Reject = Reject()):
        return await control(pid, request, kernel.reject_syscall, body.reason)

    @app.post("/api/processes/{pid}/reply")
    async def reply(pid: PID, request: Request, body: Reply):
        return await control(pid, request, kernel.resume_human, body.text)

    @app.post("/api/processes/{pid}/kill")
    async def kill(pid: PID, request: Request):
        return await control(pid, request, kernel.kill)

    @app.post("/api/processes/{pid}/pause")
    async def pause(pid: PID, request: Request):
        return await control(pid, request, kernel.pause)

    @app.post("/api/processes/{pid}/resume")
    async def resume(pid: PID, request: Request):
        return await control(pid, request, kernel.resume)

    @app.post("/api/processes/{pid}/kill-tree")
    async def kill_tree(pid: PID, request: Request):
        return await control(pid, request, kernel.kill_tree)

    @app.get("/api/events/stream")
    async def events():
        return StreamingResponse(event_stream(kernel), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app
