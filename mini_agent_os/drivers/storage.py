import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import aiosqlite

from mini_agent_os.drivers.db_lock import DatabaseLock, DatabaseLockedError
from mini_agent_os.kernel.acb import ACB, ProcessPermissions, utc_now
from mini_agent_os.kernel.memory import estimate_tokens
from mini_agent_os.kernel.ports import Event


PROCESS_TABLE = """
CREATE TABLE IF NOT EXISTS processes (
    pid INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_pid INTEGER REFERENCES processes(pid),
    goal TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN
        ('READY','RUNNING','WAITING_IO','WAITING_HUMAN','TERMINATED','KILLED',
         'WAITING_CHILD','WAITING_MSG','SLEEPING','PAUSED')),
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
"""

EXTRA_COLUMNS = {
    "root_pid": "INTEGER REFERENCES processes(pid)",
    "wait_target_pid": "INTEGER",
    "wait_until": "REAL",
    "wait_children_json": "TEXT",
    "ready_since": "REAL NOT NULL DEFAULT 0",
    "pause_requested": "INTEGER NOT NULL DEFAULT 0",
    "permissions_json": "TEXT NOT NULL DEFAULT '{}'",
}

SCHEMA = """
CREATE INDEX IF NOT EXISTS processes_parent ON processes(parent_pid);
CREATE INDEX IF NOT EXISTS processes_root ON processes(root_pid);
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
CREATE INDEX IF NOT EXISTS messages_active ON messages(pid, id) WHERE is_paged_out = 0;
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
CREATE TABLE IF NOT EXISTS file_grants (
    grant_id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_pid INTEGER NOT NULL REFERENCES processes(pid),
    target_pid INTEGER NOT NULL REFERENCES processes(pid) CHECK(target_pid <> owner_pid),
    rel_path TEXT NOT NULL,
    permission TEXT NOT NULL CHECK(permission = 'read'),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS grants_target ON file_grants(target_pid, grant_id);
"""


async def _migrate_processes(conn: aiosqlite.Connection) -> None:
    # SQLite ADD COLUMN cannot widen the legacy status CHECK. Rebuild the
    # constrained table once, leaving all referring tables and IDs in place.
    await conn.execute("PRAGMA foreign_keys=OFF")
    try:
        await conn.execute("BEGIN IMMEDIATE")
        await conn.execute(PROCESS_TABLE)
        definition = (await _rows(conn, "SELECT sql FROM sqlite_master WHERE name='processes'"))[0]["sql"]
        columns = {r["name"] for r in await _rows(conn, "PRAGMA table_info(processes)")}
        if "WAITING_CHILD" not in definition:
            indexes = await _rows(conn, "SELECT sql FROM sqlite_master WHERE tbl_name='processes' "
                                        "AND type IN ('index','trigger') AND sql IS NOT NULL")
            sequence = await _rows(conn, "SELECT seq FROM sqlite_sequence WHERE name='processes'")
            await conn.execute(PROCESS_TABLE.replace("EXISTS processes (", "EXISTS processes_new ("))
            base = {r["name"] for r in await _rows(conn, "PRAGMA table_info(processes_new)")}
            for name in columns - base:
                await conn.execute(f"ALTER TABLE processes_new ADD COLUMN {name} {EXTRA_COLUMNS[name]}")
            names = ", ".join(sorted(columns))
            await conn.execute(f"INSERT INTO processes_new ({names}) SELECT {names} FROM processes")
            await conn.execute("DROP TABLE processes")
            await conn.execute("ALTER TABLE processes_new RENAME TO processes")
            if sequence:
                await conn.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='processes'",
                                   (sequence[0]["seq"],))
            for row in indexes:
                await conn.execute(row["sql"])
        for name, declaration in EXTRA_COLUMNS.items():
            if name not in columns:
                await conn.execute(f"ALTER TABLE processes ADD COLUMN {name} {declaration}")
        if "ready_since" not in columns:
            await conn.execute("UPDATE processes SET ready_since=coalesce(strftime('%s',updated_at),0) "
                               "WHERE status='READY'")
        await conn.execute("""
            WITH RECURSIVE roots(pid, root) AS (
                SELECT pid,pid FROM processes WHERE parent_pid IS NULL
                UNION ALL SELECT p.pid,r.root FROM processes p JOIN roots r ON p.parent_pid=r.pid
            )
            UPDATE processes SET root_pid=(SELECT root FROM roots WHERE roots.pid=processes.pid)
            WHERE root_pid IS NULL
        """)
        if await _rows(conn, "PRAGMA foreign_key_check"):
            raise ValueError("Invalid references after process migration")
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    finally:
        await conn.execute("PRAGMA foreign_keys=ON")


class SQLiteStorage:
    """One connection, serialized transactions; one active kernel per database."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._connection: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._db_lock: DatabaseLock | None = None

    async def open(self) -> None:
        async with self._lock:
            if self._connection is not None:
                return
            db_path = self.path
            lock = None
            conn = None
            try:
                if db_path != ":memory:":
                    resolved = Path(db_path).resolve()
                    resolved.parent.mkdir(parents=True, exist_ok=True)
                    db_path = str(resolved)
                    lock = DatabaseLock(resolved)
                    lock.acquire()
                # Resolve connection creation before dropping the sidecar lock,
                # even if startup is cancelled while SQLite's worker opens it.
                opening = asyncio.ensure_future(aiosqlite.connect(db_path))
                try:
                    conn = await asyncio.shield(opening)
                except asyncio.CancelledError:
                    conn = await opening
                    raise
                conn.row_factory = aiosqlite.Row
                for pragma in (
                    "PRAGMA journal_mode=WAL", "PRAGMA synchronous=FULL",
                    "PRAGMA foreign_keys=ON", "PRAGMA busy_timeout=5000",
                ):
                    async with conn.execute(pragma):
                        pass
                await _migrate_processes(conn)
                await conn.executescript(SCHEMA)
                # Older databases stored zero for messages without an estimate.
                await conn.execute(
                    "UPDATE messages SET token_est = max(1, length(CAST(content AS BLOB)) / 3) "
                    "WHERE token_est = 0"
                )
                await conn.commit()
            except BaseException:
                try:
                    if conn is not None:
                        await conn.close()
                finally:
                    if lock is not None:
                        lock.close()
                raise
            self._connection = conn
            self._db_lock = lock

    def _db(self) -> aiosqlite.Connection:
        if self._connection is None:
            raise RuntimeError("Storage is not open")
        return self._connection

    async def close(self) -> None:
        async with self._lock:
            if self._connection is not None:
                try:
                    await self._connection.close()
                finally:
                    self._connection = None
                    if self._db_lock is not None:
                        self._db_lock.close()
                        self._db_lock = None

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["SQLiteTransaction"]:
        async with self._lock:
            conn = self._db()
            try:
                await conn.execute("BEGIN IMMEDIATE")
                yield SQLiteTransaction(conn)
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise

    async def create_process(self, acb: ACB, *, events: tuple[Event, ...] = ()) -> ACB:
        async with self.transaction() as tx:
            return await tx.create_process(acb, events=events)

    async def checkpoint(self, acb: ACB, messages: list[dict] | None = None,
                         *, events: tuple[Event, ...] = ()) -> None:
        async with self.transaction() as tx:
            await tx.checkpoint(acb, messages, events=events)

    async def get_active_messages(self, pid: int) -> list[dict]:
        async with self._lock:
            return await _rows(self._db(), "SELECT * FROM messages WHERE pid=? AND is_paged_out=0 ORDER BY id", pid)

    async def page_summaries(self, pid: int) -> list[dict]:
        async with self._lock:
            return await _rows(self._db(), "SELECT page_id, summary FROM memory_pages WHERE pid=? ORDER BY page_id", pid)

    async def process_counts(self, pid: int) -> dict:
        async with self._lock:
            return await _counts(self._db(), pid)

    async def get_file_grant(self, target_pid: int, grant_id: int) -> dict | None:
        async with self._lock:
            rows = await _rows(self._db(), """
                SELECT * FROM file_grants WHERE target_pid=? AND grant_id=? AND permission='read'
            """, target_pid, grant_id)
            return rows[0] if rows else None

    async def archive_page(self, pid: int, messages: list[dict], summary: str) -> Event:
        ids = [m["id"] for m in messages]
        raw = json.dumps([{"role": m["role"], "content": m["content"]} for m in messages],
                         ensure_ascii=False)
        tokens = sum(m["token_est"] for m in messages)
        now = utc_now()
        async with self.transaction() as tx:
            async with tx.conn.execute(
                "INSERT INTO memory_pages(pid, summary, raw_content, created_at) VALUES(?,?,?,?)",
                (pid, summary, raw, now),
            ) as cursor:
                page_id = cursor.lastrowid
            async with tx.conn.executemany(
                "UPDATE messages SET is_paged_out=1 WHERE pid=? AND id=? AND is_paged_out=0",
                [(pid, mid) for mid in ids],
            ) as cursor:
                if cursor.rowcount != len(ids):
                    raise ValueError("Page contains stale or foreign messages")
            event = Event("MEMORY_PAGE_OUT", f"page={page_id} messages={len(ids)} tokens={tokens}",
                          json.dumps({"page_id": page_id, "count": len(ids), "tokens_freed": tokens}))
            await tx.append_events(pid, now, (event,))
        return event

    async def get_events(self, pid: int, limit: int = 50) -> list[dict]:
        if limit <= 0:
            raise ValueError("Event limit must be positive")
        async with self._lock:
            async with self._db().execute(
                "SELECT * FROM kernel_events WHERE pid = ? ORDER BY id DESC LIMIT ?", (pid, limit)
            ) as cursor:
                rows = await cursor.fetchall()
        return [dict(row) for row in reversed(rows)]

    async def get_messages(self, pid: int) -> list[dict]:
        async with self._lock:
            return await _rows(self._db(), "SELECT * FROM messages WHERE pid=? ORDER BY id", pid)

    async def get_process(self, pid: int) -> ACB:
        async with self._lock:
            async with self._db().execute("SELECT * FROM processes WHERE pid = ?", (pid,)) as cursor:
                row = await cursor.fetchone()
        if row is None:
            raise KeyError(f"Unknown PID {pid}")
        return _decode_process(dict(row))

    async def list_processes(self) -> list[ACB]:
        async with self._lock:
            rows = await _rows(self._db(), "SELECT * FROM processes ORDER BY pid")
        return [_decode_process(row) for row in rows]


def _decode_process(row: dict) -> ACB:
    data = dict(row)
    data["permissions"] = ProcessPermissions.model_validate_json(data.pop("permissions_json"))
    return ACB.model_validate(data)


def _encode_process(acb: ACB) -> dict:
    return dict(acb.model_dump(mode="json", exclude={"pid", "permissions"}),
                permissions_json=acb.permissions.model_dump_json())


async def _rows(conn: aiosqlite.Connection, sql: str, *params) -> list[dict]:
    async with conn.execute(sql, params) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


async def _counts(conn: aiosqlite.Connection, pid: int) -> dict:
    rows = await _rows(conn, """
        SELECT (SELECT count(*) FROM memory_pages WHERE pid=?) AS memory_pages,
               (SELECT count(*) FROM ipc_messages WHERE to_pid=? AND is_read=0) AS unread_ipc,
               (SELECT count(*) FROM file_grants WHERE target_pid=?) AS received_grants
    """, pid, pid, pid)
    return rows[0]


class SQLiteTransaction:
    """Use only inside SQLiteStorage.transaction(), which owns the lock and commit."""

    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn

    async def create_process(self, acb: ACB, *, events: tuple[Event, ...] = ()) -> ACB:
        data = _encode_process(acb)
        columns = ", ".join(data)
        placeholders = ", ".join("?" for _ in data)
        async with self.conn.execute(
            f"INSERT INTO processes ({columns}) VALUES ({placeholders})", tuple(data.values())
        ) as cursor:
            pid = cursor.lastrowid
        root = (await self.get_process(acb.parent_pid)).root_pid if acb.parent_pid else pid
        await self.conn.execute("UPDATE processes SET root_pid=? WHERE pid=?", (root, pid))
        created = ACB.model_validate({**acb.model_dump(), "pid": pid, "root_pid": root})
        await self._append_messages(created, [{"role": "user", "content": acb.goal}])
        await self.append_events(created.pid, created.updated_at, events)
        return created

    async def checkpoint(self, acb: ACB, messages: list[dict] | None = None,
                         *, events: tuple[Event, ...] = ()) -> None:
        data = _encode_process(acb)
        assignments = ", ".join(f"{key} = ?" for key in data)
        async with self.conn.execute(
            f"UPDATE processes SET {assignments} WHERE pid = ?", (*data.values(), acb.pid)
        ) as cursor:
            if cursor.rowcount != 1:
                raise KeyError(f"Unknown PID {acb.pid}")
        await self._append_messages(acb, messages or [])
        await self.append_events(acb.pid, acb.updated_at, events)

    async def append_events(self, pid: int, timestamp: str, events: tuple[Event, ...]) -> None:
        if events:
            async with self.conn.executemany(
                "INSERT INTO kernel_events(pid, event_type, summary, detail_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                [(pid, *event, timestamp) for event in events],
            ):
                pass

    async def _append_messages(self, acb: ACB, messages: list[dict]) -> None:
        for message in messages:
            async with self.conn.execute(
                "INSERT INTO messages(pid, role, content, token_est, is_paged_out, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (acb.pid, message["role"], message["content"],
                 message.get("token_est") or estimate_tokens(message["content"]),
                 message.get("is_paged_out", 0), acb.updated_at),
            ):
                pass

    async def get_process(self, pid: int) -> ACB:
        rows = await _rows(self.conn, "SELECT * FROM processes WHERE pid=?", pid)
        if not rows:
            raise KeyError(f"Unknown PID {pid}")
        return _decode_process(rows[0])

    async def descendants(self, pid: int) -> list[ACB]:
        rows = await _rows(self.conn, """
            WITH RECURSIVE tree(pid, depth) AS (
                SELECT pid,0 FROM processes WHERE pid=?
                UNION ALL SELECT p.pid,t.depth+1 FROM processes p JOIN tree t ON p.parent_pid=t.pid
            )
            SELECT p.* FROM processes p JOIN tree t ON p.pid=t.pid ORDER BY t.depth,p.pid
        """, pid)
        return [_decode_process(row) for row in rows]

    async def tree_remaining(self, root_pid: int) -> int:
        rows = await _rows(self.conn, """
            SELECT (SELECT token_budget FROM processes WHERE pid=?) - sum(token_used) AS remaining
            FROM processes WHERE root_pid=?
        """, root_pid, root_pid)
        return rows[0]["remaining"]

    async def process_counts(self, pid: int) -> dict:
        return await _counts(self.conn, pid)

    async def grant_file(self, owner_pid: int, target_pid: int, rel_path: str) -> dict | None:
        async with self.conn.execute("""
            INSERT INTO file_grants(owner_pid, target_pid, rel_path, permission, created_at)
            SELECT ?, pid, ?, 'read', ? FROM processes WHERE pid=? AND pid<>?
        """, (owner_pid, rel_path, utc_now(), target_pid, owner_pid)) as cursor:
            if not cursor.rowcount:
                return None
            return {"grant_id": cursor.lastrowid, "owner_pid": owner_pid, "target_pid": target_pid,
                    "rel_path": rel_path, "permission": "read"}

    async def list_file_grants(self, target_pid: int) -> list[dict]:
        return await _rows(self.conn, """
            SELECT grant_id, owner_pid, rel_path, permission, created_at
            FROM file_grants WHERE target_pid=? ORDER BY grant_id
        """, target_pid)

    async def spawn_limits(self, pid: int) -> tuple[int, int]:
        rows = await _rows(self.conn, """
            WITH RECURSIVE ancestors(pid) AS (
                SELECT parent_pid FROM processes WHERE pid=?
                UNION
                SELECT p.parent_pid FROM processes p JOIN ancestors a ON p.pid=a.pid
            )
            SELECT count(pid) AS depth,
                   (SELECT count(*) FROM processes WHERE parent_pid=?) AS children
            FROM ancestors
        """, pid, pid)
        return rows[0]["depth"], rows[0]["children"]

    async def list_children(self, pid: int) -> list[dict]:
        return await _rows(self.conn, """
            SELECT pid, status, step_count, token_used, result, error_reason
            FROM processes WHERE parent_pid=? ORDER BY pid
        """, pid)

    async def send_msg(self, pid: int, to_pid: int, payload: str) -> int | None:
        async with self.conn.execute("""
            INSERT INTO ipc_messages(from_pid, to_pid, payload, created_at)
            SELECT ?, pid, ?, ? FROM processes WHERE pid=? AND pid<>?
        """, (pid, payload, utc_now(), to_pid, pid)) as cursor:
            return cursor.lastrowid if cursor.rowcount else None

    async def read_msg(self, pid: int, limit: int) -> list[dict]:
        rows = await _rows(self.conn, """
            SELECT id, from_pid, payload, created_at FROM ipc_messages
            WHERE to_pid=? AND is_read=0 ORDER BY id LIMIT ?
        """, pid, limit)
        if rows:
            await self.conn.execute(
                "UPDATE ipc_messages SET is_read=1 WHERE to_pid=? AND is_read=0 AND id<=?",
                (pid, rows[-1]["id"]),
            )
        return rows

    async def recall(self, pid: int, page_id: int | None, terms: list[str], limit: int) -> list[dict]:
        fields = "p.page_id, p.summary, substr(p.raw_content, 1, 4000) AS raw_content"
        if page_id is not None:
            return await _rows(self.conn,
                               f"SELECT {fields} FROM memory_pages p WHERE p.pid=? AND p.page_id=?",
                               pid, page_id)
        if not terms:
            return []
        match = " AND ".join(f'"{term}"' for term in terms)
        pages = await _rows(self.conn, f"""
            SELECT {fields} FROM memory_pages p
            JOIN memory_pages_fts ON memory_pages_fts.rowid=p.page_id
            WHERE p.pid=? AND memory_pages_fts MATCH ?
            ORDER BY memory_pages_fts.rank, p.page_id DESC LIMIT ?
        """, pid, match, limit)
        # unicode61 can treat an entire unspaced Chinese sentence as a single
        # token. On a miss, allow literal substring search within this PID only.
        if not pages and len(terms) == 1 and any("\u3400" <= c <= "\u9fff" for c in terms[0]):
            return await _rows(self.conn, f"""
                SELECT {fields} FROM memory_pages p
                WHERE p.pid=? AND (instr(p.summary, ?) OR instr(p.raw_content, ?))
                ORDER BY p.page_id DESC LIMIT ?
            """, pid, terms[0], terms[0], limit)
        return pages
