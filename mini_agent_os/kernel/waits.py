"""Evaluate blocking conditions only inside the transaction writing the checkpoint."""
import json
from dataclasses import dataclass

from mini_agent_os.kernel.acb import ACB, ProcessStatus as S, TERMINAL
from mini_agent_os.kernel.ports import TransactionPort


@dataclass(frozen=True)
class Wait:
    status: S
    seconds: float
    child_pid: int | None = None


async def evaluate(tx: TransactionPort, process: ACB, now: float, *, starting: bool = False) -> tuple[dict | None, str | None]:
    """Return a completed observation, or a snapshot of the children still awaited."""
    # A late sender must not consume mail on behalf of an expired wait, even
    # when it wins the control lock before the timer callback.
    if not starting and (process.wait_until is None or now >= process.wait_until):
        if process.status == S.SLEEPING:
            return {"ok": True, "event": "WAIT_TIMEOUT"}, None
        return {"ok": False, "event": "WAIT_TIMEOUT", "error": "WAIT_TIMEOUT"}, None
    if process.status == S.WAITING_CHILD:
        children = await tx.list_children(process.pid)
        target = process.wait_target_pid
        if target is not None:
            children = [p for p in children if p["pid"] == target]
            if not children:
                return {"ok": False, "error": "NOT_DIRECT_CHILD"}, None
        active = [p["pid"] for p in children if p["status"] not in TERMINAL]
        if starting and target is None and not active:
            return {"ok": True, "children": children}, None
        # Never wake wait-any for children that had already exited before the wait.
        watched = json.loads(process.wait_children_json) if process.wait_children_json else None
        for child in children:
            eligible = target is not None or (not starting and (watched is None or child["pid"] in watched))
            if child["status"] in TERMINAL and eligible:
                return {"ok": True, **child}, None
        if not children:
            return {"ok": True, "children": []}, None
        snapshot = json.dumps(active)
    else:
        snapshot = None
        if process.status == S.WAITING_MSG:
            messages = await tx.read_msg(process.pid, 50)
            if messages:
                return {"ok": True, "messages": messages}, None
    return None, snapshot
