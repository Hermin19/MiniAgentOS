"""Hold an OS lock for the lifetime of a disk-backed database connection."""
import errno
import json
import os
from pathlib import Path

from mini_agent_os.kernel.acb import utc_now


class DatabaseLockedError(RuntimeError):
    pass


class DatabaseLock:
    def __init__(self, db_path: Path) -> None:
        self.path = db_path.with_name(db_path.name + ".lock")
        self.handle = None

    def acquire(self) -> None:
        # Leave the sidecar in place. Unlinking would let another instance
        # lock a different inode while the original lock is still held.
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        handle = os.fdopen(fd, "r+b", buffering=0)
        try:
            try:
                if os.name == "nt":
                    import msvcrt

                    # Lock a byte beyond the metadata so it remains readable.
                    handle.seek(1 << 20)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise DatabaseLockedError(f"Database is already in use: {self.path.name}") from None
                raise
            handle.seek(0)
            handle.write((json.dumps({"pid": os.getpid(), "started_at": utc_now()}) + "\n").encode("ascii"))
            handle.truncate()
        except BaseException:
            handle.close()
            raise
        self.handle = handle

    def close(self) -> None:
        if self.handle is not None:
            self.handle.close()
            self.handle = None
