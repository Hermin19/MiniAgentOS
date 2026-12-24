import heapq
import itertools

from mini_agent_os.kernel.acb import ACB, ProcessStatus


def quota_error(acb: ACB) -> str | None:
    if acb.token_used >= acb.token_budget:
        return "QUOTA_EXCEEDED"
    if acb.step_count >= acb.max_steps:
        return "MAX_STEPS_EXCEEDED"
    return None


class Scheduler:
    """Strict priority; least recently run first within one priority class."""

    def __init__(self) -> None:
        self._heap: list[tuple[int, float, int, int]] = []
        self._queued: set[int] = set()
        self._sequence = itertools.count()

    def enqueue(self, acb: ACB) -> None:
        if acb.status != ProcessStatus.READY:
            raise ValueError("Only READY processes may be enqueued")
        if acb.pid not in self._queued:
            heapq.heappush(self._heap, (acb.priority, acb.last_run_at, next(self._sequence), acb.pid))
            self._queued.add(acb.pid)

    def discard(self, pid: int) -> None:
        if pid in self._queued:
            self._queued.remove(pid)
            self._heap = [entry for entry in self._heap if entry[3] != pid]
            heapq.heapify(self._heap)

    def pop(self) -> int | None:
        if not self._heap:
            return None
        pid = heapq.heappop(self._heap)[3]
        self._queued.remove(pid)
        return pid

    def __bool__(self) -> bool:
        return bool(self._heap)
