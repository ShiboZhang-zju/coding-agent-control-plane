"""Shared router types, budget helpers, attention flags, and goal lease."""
from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from ld.goal_store import (
    DEFAULT_LIFETIME_DECISIONS,
    DEFAULT_LIFETIME_TASKS,
    GoalLeaseLost,
)

_SECURITY_DOMAINS = {"local", "shareable"}
_HUMAN_ATTENTION_FLAGS = {
    "needs_approval",
    "dispatch_unknown",
    "suspected_lost",
    "session_binding_conflict",
    # A tool call was refused because no approval prompt can be answered in an
    # unattended session (job 89303e1f). Re-submitting the same task is refused
    # identically, so only a human can resolve it: grant the capability, change
    # the task, or abandon it. The verdict stays `rejected` either way — handing
    # the task over does not make it accepted.
    "permission_blocked",
    # The Worker had no usable login and executed nothing. Only a human can
    # repair that, so LD must hand the task over instead of retrying.
    "worker_not_authenticated",
}


@dataclass(frozen=True)
class _GoalBudget:
    """Effective budgets for one ``run_goal`` call.

    ``quantum_decisions`` / ``quantum_tasks`` only apply in per-call (scheduler)
    mode; ``lifetime_decisions`` / ``lifetime_tasks`` are absolute caps stored
    on the goal row in per-call mode, and the caller's explicit values in
    absolute mode.
    """

    per_call: bool
    quantum_decisions: int = 0
    quantum_tasks: int = 0
    lifetime_decisions: int = 0
    lifetime_tasks: int = 0


def _resolve_goal_budget(goal_store, goal_id: str, *, budget_is_per_call: bool,
                         quantum_decisions: int, quantum_tasks: int,
                         lifetime_max_decisions: int | None,
                         lifetime_max_tasks: int | None) -> _GoalBudget:
    if not budget_is_per_call:
        # M4-B contract: the caller's numbers are absolute for the whole goal.
        return _GoalBudget(per_call=False,
                           lifetime_decisions=quantum_decisions,
                           lifetime_tasks=quantum_tasks)
    # Scheduler mode: stamp the lifetime budgets once (first writer wins) and
    # read back whatever is stored — a later wake-up, a restart or a human
    # resume can never enlarge them.
    goal_store.ensure_lifetime_budget(
        goal_id,
        max_decisions=(lifetime_max_decisions
                       if lifetime_max_decisions is not None
                       else DEFAULT_LIFETIME_DECISIONS),
        max_tasks=(lifetime_max_tasks
                   if lifetime_max_tasks is not None
                   else DEFAULT_LIFETIME_TASKS))
    stored = goal_store.get(goal_id) or {}
    return _GoalBudget(
        per_call=True,
        quantum_decisions=quantum_decisions,
        quantum_tasks=quantum_tasks,
        lifetime_decisions=int(stored.get("max_decisions_total")
                               or DEFAULT_LIFETIME_DECISIONS),
        lifetime_tasks=int(stored.get("max_tasks_total")
                           or DEFAULT_LIFETIME_TASKS))


class DecisionModel(Protocol):
    """Small injectable boundary; no Agent Framework is required."""

    def decide(self, decision_input: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return one JSON-shaped M4-A decision."""



@dataclass
class _GoalLease:
    """Fenced goal lease held by one ``run_goal`` call."""

    store: Any
    goal_id: str
    owner: str
    token: int
    lost: threading.Event = None  # type: ignore[assignment]
    _stop: threading.Event = None  # type: ignore[assignment]
    _thread: threading.Thread | None = None

    def __post_init__(self) -> None:
        self.lost = threading.Event()
        self._stop = threading.Event()

    def start_heartbeat(self) -> None:
        interval = max(float(self.store.lease_s) / 3.0, 0.2)

        def beat() -> None:
            while not self._stop.wait(interval):
                try:
                    if not self.store.renew_lease(self.goal_id, self.owner, self.token):
                        self.lost.set()
                        return
                except Exception:  # noqa: BLE001 - any failure means "not proven ours"
                    self.lost.set()
                    return

        self._thread = threading.Thread(
            target=beat, name=f"ld-lease-{self.goal_id}", daemon=True)
        self._thread.start()

    def stop_heartbeat(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def check(self) -> None:
        if self.lost.is_set():
            raise GoalLeaseLost(self.goal_id, self.token, None)

    def renew_or_raise(self) -> None:
        """Synchronous fenced renewal immediately before a side effect."""
        self.check()
        if not self.store.renew_lease(self.goal_id, self.owner, self.token):
            self.lost.set()
            current = (self.store.get(self.goal_id) or {}).get("lease_token")
            raise GoalLeaseLost(self.goal_id, self.token, current)
