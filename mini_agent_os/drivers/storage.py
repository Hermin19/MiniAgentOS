import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import aiosqlite

from mini_agent_os.kernel.acb import ACB
from mini_agent_os.kernel.ports import Event


SCHEMA = """
CREATE TABLE IF NOT EXISTS processes (
    pid INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_pid INTEGER REFERENCES processes(pid),
    goal TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN
        ('READY','RUNNING','WAITING_IO','WAITING_HUMAN','TERMINATED','KILLED')),
    priority INTEGER NOT NULL DEFAULT 5 CHECK(priority >= 0),
    token_used INTEGER NOT NULL DEFAULT 0 CHECK(token_used >= 0),
    token_budget INTEGER NOT NULL CHECK(token_budget >= 0),
    step_count INTEGER NOT NULL DEFAULT 0 CHECK(step_count >= 0),
    max_steps INTEGER NOT NULL CHECK(max_steps >= 0),
    pending_syscall_json TEXT,
    result TEXT,
    error_reason TEXT,
    last_run_at REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kernel_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pid INTEGER NOT NULL REFERENCES processes(pid),
    event_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    detail_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_pid_id ON kernel_events(pid, id);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pid INTEGER NOT NULL REFERENCES processes(pid),
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    token_est INTEGER NOT NULL DEFAULT 0 CHECK(token_est >= 0),
    is_paged_out INTEGER NOT NULL DEFAULT 0 CHECK(is_paged_out IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_pid_id ON messages(pid, id);
CREATE TABLE IF NOT EXISTS memory_pages (
    page_id INTEGER PRIMARY KEY AUTOINCREMENT,
    pid INTEGER NOT NULL REFERENCES processes(pid),
    summary TEXT NOT NULL,
    raw_content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_pages_pid ON memory_pages(pid);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_pages_fts USING fts5(
    summary, raw_content, content='memory_pages', content_rowid='page_id'
);
CREATE TRIGGER IF NOT EXISTS memory_pages_insert AFTER INSERT ON memory_pages BEGIN
    INSERT INTO memory_pages_fts(rowid, summary, raw_content)
    VALUES(new.page_id, new.summary, new.raw_content);
END;
CREATE TRIGGER IF NOT EXISTS memory_pages_delete AFTER DELETE ON memory_pages BEGIN
    INSERT INTO memory_pages_fts(memory_pages_fts, rowid, summary, raw_content)
    VALUES('delete', old.page_id, old.summary, old.raw_content);
END;
CREATE TRIGGER IF NOT EXISTS memory_pages_update AFTER UPDATE ON memory_pages BEGIN
    INSERT INTO memory_pages_fts(memory_pages_fts, rowid, summary, raw_content)
    VALUES('delete', old.page_id, old.summary, old.raw_content);
    INSERT INTO memory_pages_fts(rowid, summary, raw_content)
    VALUES(new.page_id, new.summary, new.raw_content);
END;
CREATE TABLE IF NOT EXISTS ipc_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_pid INTEGER NOT NULL REFERENCES processes(pid),
    to_pid INTEGER NOT NULL REFERENCES processes(pid),
    payload TEXT NOT NULL,
    is_read INTEGER NOT NULL DEFAULT 0 CHECK(is_read IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ipc_inbox ON ipc_messages(to_pid, is_read, id);
"""


class SQLiteStorage:
    """One connection, serialized transactions; one active kernel per database."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._connection: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        async with self._lock:
            if self._connection is not None:
                return
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(self.path)
            try:
                conn.row_factory = aiosqlite.Row
                for pragma in (
                    "PRAGMA journal_mode=WAL", "PRAGMA synchronous=FULL",
                    "PRAGMA foreign_keys=ON", "PRAGMA busy_timeout=5000",
                ):
                    async with conn.execute(pragma):
                        pass
                await conn.executescript(SCHEMA)
                await conn.commit()
            except BaseException:
                await conn.close()
                raise
            self._connection = conn

    def _db(self) -> aiosqlite.Connection:
        if self._connection is None:
            raise RuntimeError("Storage is not open")
        return self._connection

    async def close(self) -> None:
        async with self._lock:
            if self._connection is not None:
                await self._connection.close()
                self._connection = None

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self._lock:
            conn = self._db()
            await conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise

    async def create_process(self, acb: ACB, *, events: tuple[Event, ...] = ()) -> ACB:
        data = acb.model_dump(mode="json", exclude={"pid"})
        columns = ", ".join(data)
        placeholders = ", ".join("?" for _ in data)
        async with self._transaction() as conn:
            async with conn.execute(
                f"INSERT INTO processes ({columns}) VALUES ({placeholders})", tuple(data.values())
            ) as cursor:
                pid = cursor.lastrowid
            created = ACB.model_validate({**acb.model_dump(), "pid": pid})
            await self._append_messages(conn, created, [{"role": "user", "content": acb.goal}])
            await self._append_events(conn, created, events)
        return created

    async def checkpoint(self, acb: ACB, messages: list[dict] | None = None,
                         *, events: tuple[Event, ...] = ()) -> None:
        data = acb.model_dump(mode="json", exclude={"pid"})
        assignments = ", ".join(f"{key} = ?" for key in data)
        async with self._transaction() as conn:
            async with conn.execute(
                f"UPDATE processes SET {assignments} WHERE pid = ?", (*data.values(), acb.pid)
            ) as cursor:
                if cursor.rowcount != 1:
                    raise KeyError(f"Unknown PID {acb.pid}")
            await self._append_messages(conn, acb, messages or [])
            await self._append_events(conn, acb, events)

    async def _append_events(self, conn: aiosqlite.Connection, acb: ACB, events: tuple[Event, ...]) -> None:
        if events:
            async with conn.executemany(
                "INSERT INTO kernel_events(pid, event_type, summary, detail_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                [(acb.pid, *event, acb.updated_at) for event in events],
            ):
                pass

    async def get_events(self, pid: int, limit: int = 50) -> list[dict]:
        if limit <= 0:
            raise ValueError("Event limit must be positive")
        async with self._lock:
            async with self._db().execute(
                "SELECT * FROM kernel_events WHERE pid = ? ORDER BY id DESC LIMIT ?", (pid, limit)
            ) as cursor:
                rows = await cursor.fetchall()
        return [dict(row) for row in reversed(rows)]

    async def _append_messages(self, conn: aiosqlite.Connection, acb: ACB, messages: list[dict]) -> None:
        for message in messages:
            async with conn.execute(
                "INSERT INTO messages(pid, role, content, token_est, is_paged_out, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (acb.pid, message["role"], message["content"], message.get("token_est", 0),
                 message.get("is_paged_out", 0), acb.updated_at),
            ):
                pass

    async def get_process(self, pid: int) -> ACB:
        async with self._lock:
            async with self._db().execute("SELECT * FROM processes WHERE pid = ?", (pid,)) as cursor:
                row = await cursor.fetchone()
        if row is None:
            raise KeyError(f"Unknown PID {pid}")
        return ACB.model_validate(dict(row))

    async def list_processes(self) -> list[ACB]:
        async with self._lock:
            async with self._db().execute("SELECT * FROM processes ORDER BY pid") as cursor:
                rows = await cursor.fetchall()
        return [ACB.model_validate(dict(row)) for row in rows]

    async def get_messages(self, pid: int) -> list[dict]:
        async with self._lock:
            async with self._db().execute(
                "SELECT * FROM messages WHERE pid = ? ORDER BY id", (pid,)
            ) as cursor:
                rows = await cursor.fetchall()
        return [dict(row) for row in rows]
