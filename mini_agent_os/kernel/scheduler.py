"""Small ready set with dynamic priorities and persistent UTC wait deadlines."""
import time
from typing import Callable

from mini_agent_os.config import SchedulerConfig
from mini_agent_os.kernel.acb import ACB, ProcessStatus, WAITING


def quota_error(acb: ACB) -> str | None:
    if acb.token_used >= acb.token_budget:
        return "QUOTA_EXCEEDED"
    if acb.step_count >= acb.max_steps:
        return "MAX_STEPS_EXCEEDED"
    return None


class Scheduler:
    def __init__(self, config: SchedulerConfig | None = None, clock: Callable[[], float] = time.time):
        self.config = config or SchedulerConfig()
        self.clock = clock
        self._ready: dict[int, ACB] = {}
        self.deadlines: dict[int, float] = {}

    def enqueue(self, acb: ACB) -> None:
        if acb.status != ProcessStatus.READY:
            raise ValueError("Only READY processes may be enqueued")
        self._ready[acb.pid] = acb

    def discard(self, pid: int) -> None:
        self._ready.pop(pid, None)
        self.deadlines.pop(pid, None)

    def track(self, acb: ACB) -> None:
        self.discard(acb.pid)
        if acb.status == ProcessStatus.READY:
            self.enqueue(acb)
        elif acb.status in WAITING and acb.wait_until is not None:
            self.deadlines[acb.pid] = acb.wait_until

    def effective_priority(self, acb: ACB, now: float) -> int:
        intervals = int(max(0, now - acb.ready_since) / self.config.aging_interval_sec)
        return max(self.config.min_effective_priority, acb.priority - intervals * self.config.aging_step)

    def pop(self) -> int | None:
        if not self._ready:
            return None
        # Ranking changes with elapsed time, so a static heap key would go stale.
        now = self.clock()
        best = min(self._ready.values(), key=lambda p: (
            self.effective_priority(p, now), p.ready_since, p.last_run_at, p.pid
        ))
        del self._ready[best.pid]
        return best.pid

    def next_timeout(self) -> float | None:
        if not self.deadlines:
            return None
        return max(0.0, min(self.deadlines.values()) - self.clock())

    def __len__(self) -> int:
        return len(self._ready)
