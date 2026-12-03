"""Persistent bounded goal advancement, pending-step recovery, and handoffs."""
from __future__ import annotations

import json
import time
from collections.abc import Mapping
from typing import Any

from ld.decision import LDDecision
from ld.goal_store import goal_identity, step_idempotency_key

from .models import (
    _HUMAN_ATTENTION_FLAGS,
    _GoalBudget,
    _GoalLease,
    _resolve_goal_budget,
)


class _GoalEngineMixin:
    # ------------------------------------------------------------------ #
    # M4-B: bounded, persistent goal advancement
    # ------------------------------------------------------------------ #
    def run_goal(
        self,
        goal: str,
        project_id: str,
        goal_store,
        *,
        max_decisions: int = 10,
        max_tasks: int = 3,
        max_stalled_inspections: int = 3,
        poll_interval_s: float | None = None,
        max_wait_s: float | None = None,
        lease_owner: str | None = None,
        resume: bool = False,
        resume_note: str = "",
        heartbeat: bool = True,
        budget_is_per_call: bool = False,
        lifetime_max_decisions: int | None = None,
        lifetime_max_tasks: int | None = None,
        retry_feedback: str | None = None,
    ) -> dict[str, Any]:
        """Advance one persistent goal by one auditable transition at a time.

        Never an unbounded loop: every iteration performs at most one model
        decision, one action and one transactional goal transition.  Limits
        (model-decision budget, task budget, stalled inspections, model
        failures, human-attention flags) all stop the goal in an explicit
        state.  ``poll_interval_s=None`` (default) returns as soon as the goal
        waits on an in-flight task.

        Budget semantics (M4-C reliability closure):

        * ``budget_is_per_call=False`` (default, the M4-B contract): the
          budgets are **absolute for the whole goal** — an Owner re-running
          ``run-goal`` cannot silently exceed the limit by asking again.
        * ``budget_is_per_call=True`` (scheduler mode): ``max_decisions`` /
          ``max_tasks`` are a **per-call quantum** — how many decisions this
          one wake-up may spend.  The *lifetime* bound lives on the goal row
          (``max_decisions_total`` / ``max_tasks_total``), is stamped once on
          the first advancement (from ``lifetime_max_decisions`` /
          ``lifetime_max_tasks`` or the store defaults) and is never enlarged
          by automation or by a human ``resume``.  Exhausting the quantum
          merely returns control ("per-call decision budget exhausted") while
          the goal stays advanceable; exhausting the lifetime stops the goal
          in ``needs_human``.

        Reliability (M4 reliability closure):

        * the lease carries a fencing token; every goal write is conditioned on
          it, and a heartbeat renews it during long model calls;
        * a task submission is persisted as a ``pending`` step *before* the
          side effect and uses a system-generated idempotency key derived from
          (goal, step); a restart reconciles a pending step from the Ledger
          (adopt the existing WorkItem, or replay the persisted decision)
          before ever asking the model again;
        * ``resume=True`` lifts a ``needs_human`` goal under the lease, as one
          step of the same contiguous history.
        """
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal must be a non-empty string")
        if max_decisions < 1 or max_tasks < 1:
            raise ValueError("max_decisions and max_tasks must be >= 1")
        normalized_goal = goal.strip()
        selected_id = self._resolve_project_id(self._tools.list_projects(), project_id)
        goal_id, goal_ref = goal_identity(normalized_goal, selected_id)
        goal_store.get_or_create(goal_id, selected_id, normalized_goal, goal_ref)
        budget = _resolve_goal_budget(
            goal_store, goal_id, budget_is_per_call=budget_is_per_call,
            quantum_decisions=max_decisions, quantum_tasks=max_tasks,
            lifetime_max_decisions=lifetime_max_decisions,
            lifetime_max_tasks=lifetime_max_tasks)
        owner = lease_owner or goal_store.default_owner()
        leased = goal_store.acquire_lease(goal_id, owner)
        lease = _GoalLease(goal_store, goal_id, owner, int(leased["lease_token"]))
        if heartbeat:
            lease.start_heartbeat()
        try:
            if resume and (goal_store.get(goal_id) or {}).get("status") == "needs_human":
                goal_store.resume(
                    goal_id, note=resume_note or "resumed by the Human Owner after review",
                    token=lease.token)
            return self._advance_goal_loop(
                goal_id=goal_id, goal_ref=goal_ref, project_id=selected_id,
                normalized_goal=normalized_goal, goal_store=goal_store,
                budget=budget,
                max_stalled_inspections=max_stalled_inspections,
                poll_interval_s=poll_interval_s, max_wait_s=max_wait_s,
                lease=lease, retry_feedback=retry_feedback)
        finally:
            lease.stop_heartbeat()
            goal_store.release_lease(goal_id, owner, lease.token)

    def _advance_goal_loop(
        self, *, goal_id: str, goal_ref: str, project_id: str,
        normalized_goal: str, goal_store, budget: "_GoalBudget",
        max_stalled_inspections: int, poll_interval_s: float | None,
        max_wait_s: float | None, lease: "_GoalLease",
        retry_feedback: str | None = None,
    ) -> dict[str, Any]:
        deadline = (time.time() + max_wait_s
                    if poll_interval_s is not None and max_wait_s else None)
        # The per-call cap is frozen from the *entry* observation: a quantum
        # granted by one wake-up must not grow while the call runs.
        per_call_cap = (int((goal_store.get(goal_id) or {})
                            .get("model_decision_count", 0))
                        + budget.quantum_decisions)
        stalled = 0
        last_result: dict[str, Any] | None = None
        while True:
            lease.check()
            goal = goal_store.get(goal_id) or {}
            pending = goal_store.pending_step(goal_id)
            if pending is not None:
                # Crash recovery first: never re-plan a step that may already
                # have produced a WorkItem.
                step = int(pending["step"])
                result = self._reconcile_pending_step(
                    pending, goal=goal, goal_id=goal_id, goal_ref=goal_ref,
                    project_id=project_id, normalized_goal=normalized_goal,
                    goal_store=goal_store, max_tasks=budget.lifetime_tasks,
                    lease=lease)
                transition = self._commit_goal_step(
                    goal_store, goal_id, goal, result, step, lease,
                    pending=True, decision=pending.get("decision") or {})
                last_result = result
            else:
                if goal.get("status") in ("needs_human", "completed", "failed"):
                    return self._goal_report(goal_id, project_id, goal_ref, goal_store,
                                             last_result, reason="goal is not active")
                spent = int(goal.get("model_decision_count", 0))
                if spent >= budget.lifetime_decisions:
                    goal_store.stop_goal(
                        goal_id, lease.token, "needs_human",
                        {"stop": "lifetime decision budget exhausted",
                         "model_decision_count": spent,
                         "max_decisions_total": budget.lifetime_decisions})
                    return self._goal_report(
                        goal_id, project_id, goal_ref, goal_store, last_result,
                        reason="lifetime decision budget exhausted")
                if budget.per_call and spent >= per_call_cap:
                    # The quantum of *this* wake-up is spent while the goal
                    # still has lifetime budget: return control normally.  The
                    # goal stays advanceable — exhausting a per-call quota is
                    # never a failure and must not park the goal.
                    return self._goal_report(
                        goal_id, project_id, goal_ref, goal_store, last_result,
                        reason="per-call decision budget exhausted")
                step = int(goal.get("decision_count", 0)) + 1
                goal_context = self._goal_context(
                    goal, goal_store, goal_ref, budget)
                result = self.run_once(
                    normalized_goal, project_id=project_id,
                    goal_context=goal_context, goal_ref=goal_ref,
                    submit_executor=self._make_goal_submit_executor(
                        project_id=project_id, goal_ref=goal_ref, goal=goal,
                        max_tasks=budget.lifetime_tasks, goal_id=goal_id, step=step,
                        goal_store=goal_store, lease=lease, replay=False),
                    retry_feedback=retry_feedback)
                # Feedback is consumed by the first model call of this
                # invocation; never let it leak into later steps' inputs.
                retry_feedback = None
                if result.get("model_call_failed"):
                    # Transport failure: no decision was made, so no step is
                    # opened or committed.  The goal keeps its status and the
                    # next holder retries the *same* step number; backoff and
                    # escalation belong to the caller (LDGoalRunner), and the
                    # failure text stays queryable there.
                    return self._goal_report(
                        goal_id, project_id, goal_ref, goal_store, result,
                        reason="model_call_failed")
                opened = goal_store.pending_step(goal_id)
                transition = self._commit_goal_step(
                    goal_store, goal_id, goal, result, step, lease,
                    pending=bool(opened and int(opened["step"]) == step),
                    decision=result.get("decision") or {})
                last_result = result

            if result.get("action") == "inspect" and not result.get("task_id"):
                stalled += 1
            else:
                stalled = 0
            if stalled >= max_stalled_inspections:
                goal_store.stop_goal(
                    goal_id, lease.token, "needs_human",
                    {"stop": "stalled: repeated inspections without progress"})
                return self._goal_report(goal_id, project_id, goal_ref, goal_store,
                                         last_result, reason="stalled")

            if transition == "waiting":
                if deadline is None or time.time() >= deadline:
                    return self._goal_report(goal_id, project_id, goal_ref, goal_store,
                                             last_result, reason="waiting for task")
                if poll_interval_s:
                    # Let the control plane observe the Worker before the next
                    # decision; a ledger-only plane cannot refresh and the
                    # caller's runtime owns observation in that case.
                    try:
                        self._tools.service.plane.refresh_known_jobs()
                    except Exception:  # noqa: BLE001 - refresh is best effort
                        pass
                    time.sleep(poll_interval_s)
                continue
            if transition in ("needs_human", "completed", "failed"):
                return self._goal_report(goal_id, project_id, goal_ref, goal_store,
                                         last_result, reason=transition)
            # active -> next decision immediately

    def _reconcile_pending_step(self, pending: dict, *, goal: dict, goal_id: str,
                                goal_ref: str, project_id: str, normalized_goal: str,
                                goal_store, max_tasks: int,
                                lease: "_GoalLease") -> dict[str, Any]:
        """Resolve a step persisted before its side effect completed.

        The WorkItem, if any, is found by the deterministic step key.  If it
        exists it is adopted; otherwise the *persisted* decision is replayed
        through the same safety gates.  The model is never consulted.
        """
        step = int(pending["step"])
        decision_map = pending.get("decision") or {}
        key = step_idempotency_key(goal_id, step)
        existing = self._tools.service.store.by_idempotency_key(key)
        if existing:
            flags: set[str] = set()
            try:
                status = self._tools.get_task_status(existing["task_id"])
                flags = set(status.get("attention_flags") or []) & _HUMAN_ATTENTION_FLAGS
            except KeyError:
                flags = {"task_status_unavailable"}
            if existing.get("queue_status") == "needs_approval":
                flags.add("needs_approval")
            return {
                "action": "submit_task",
                "project_id": existing.get("project_id"),
                "reason": "recovered pending step: adopted the existing WorkItem",
                "evidence_refs": [f"task:{existing['task_id']}"],
                "task_id": existing["task_id"],
                "next_state": "human_required" if flags else "task_submitted",
                "executed": True,
                "dry_run": False,
                "decision_source": "recovery",
                "decision": decision_map,
                "blocking_reasons": sorted(flags),
                "recovered": "adopted",
                "result": {"task_id": existing["task_id"],
                           "ld_handoff_upgrade": bool(
                               (existing.get("metadata") or {}).get("handoff"))},
            }
        result = self.run_once(
            normalized_goal, project_id=project_id, goal_ref=goal_ref,
            replay_decision=decision_map,
            submit_executor=self._make_goal_submit_executor(
                project_id=project_id, goal_ref=goal_ref, goal=goal,
                max_tasks=max_tasks, goal_id=goal_id, step=step,
                goal_store=goal_store, lease=lease, replay=True))
        result["recovered"] = "replayed"
        result["decision_source"] = "recovery"
        return result

    def _commit_goal_step(self, goal_store, goal_id: str, goal: dict, result: dict,
                          step: int, lease: "_GoalLease", *, pending: bool,
                          decision: Mapping[str, Any]) -> str:
        fields, status = self._goal_transition_fields(goal, result, step)
        outcome = {
            "action": result.get("action"),
            "next_state": result.get("next_state"),
            "task_id": result.get("task_id"),
            "executed": bool(result.get("executed")),
            "blocking_reasons": result.get("blocking_reasons") or [],
            "recovered": result.get("recovered"),
            # Why the step ended where it did (e.g. the exact refusal of a
            # failed submission), so neither the owner nor the next decision
            # has to guess.  Bounded; never contains prompts or credentials.
            "decision_source": result.get("decision_source"),
            "reason": str(result.get("reason") or "")[:600],
            # Bounded snapshot of an inspection result so the *next* decision
            # can use what the LD just queried instead of querying again (and
            # so an interrupted query flow survives a restart).  Surfacing to
            # the model is gated on the authorized security domains in
            # ``_goal_context``.
            "inspection_result": self._inspection_summary(result),
        }
        if pending:
            goal_store.commit_step(goal_id, step, outcome, fields, lease.token)
        else:
            goal_store.record_step(goal_id, step, dict(decision), outcome, fields,
                                   lease.token)
        return status

    @classmethod
    def _inspection_summary(cls, result: dict) -> dict[str, Any] | None:
        """Bounded, valid JSON structure for the next inspect decision.

        A raw string slice can cut JSON in the middle of an ID or value.  Keep
        the authoritative shape instead: identity/status/evidence fields are
        projected first, long payloads are clipped, and the result remains a
        normal JSON object that survives the GoalStore round-trip.
        """
        if result.get("action") != "inspect":
            return None
        raw = result.get("result")
        if not isinstance(raw, Mapping):
            return None
        projected, truncated = cls._project_inspection_value(raw)
        if not isinstance(projected, dict):
            return None
        projected["truncated"] = bool(truncated)
        if cls._inspection_json_bytes(projected) <= 1_500:
            return projected

        # Stable fallback: retain the fields required to continue the query,
        # never an arbitrary prefix of the serialized payload.
        obj = raw.get("object") if isinstance(raw.get("object"), Mapping) else {}
        detail = raw.get("detail") if isinstance(raw.get("detail"), Mapping) else {}
        continuation = (raw.get("continuation")
                        if isinstance(raw.get("continuation"), Mapping) else {})
        fallback = {
            "schema_version": raw.get("schema_version"),
            "level": raw.get("level"),
            "project_id": raw.get("project_id"),
            "object": {key: obj.get(key) for key in (
                "object_type", "object_id", "status", "expandable",
                "related_total", "related_omitted") if key in obj},
            "detail": {key: detail.get(key) for key in (
                "evidence_id", "work_item_id", "attempt_id", "entry_id",
                "task_id", "project_id", "state", "verdict", "queue_status",
                "kind", "verification", "security_domain",
                "session_reference_id", "context_version") if key in detail},
            "continuation": {key: continuation.get(key) for key in (
                "has_more", "next_cursor") if key in continuation},
            "truncated": True,
        }
        if cls._inspection_json_bytes(fallback) > 1_500:
            # Cursor size is independently bounded by the recall validator, but
            # an unusually large one must not evict object identity.
            fallback["continuation"].pop("next_cursor", None)
            fallback["continuation"]["cursor_omitted"] = True
        return fallback

    @classmethod
    def _project_inspection_value(
        cls, value: Any, *, depth: int = 0,
    ) -> tuple[Any, bool]:
        if depth > 4:
            return None, True
        if isinstance(value, str):
            if len(value) <= 240:
                return value, False
            return value[:239] + "…", True
        if value is None or isinstance(value, (bool, int, float)):
            return value, False
        if isinstance(value, Mapping):
            priority = {
                name: index for index, name in enumerate((
                    "schema_version", "level", "project_id", "object",
                    "object_type", "object_id", "status", "detail",
                    "evidence_id", "work_item_id", "attempt_id", "entry_id",
                    "task_id", "state", "verdict", "queue_status", "kind",
                    "verification", "security_domain", "evidence_refs",
                    "evidence_ids", "session_reference_id", "context_version",
                    "counts", "blocked_tasks", "narrative_progress",
                    "continuation", "has_more", "next_cursor"))}
            items = sorted(
                value.items(),
                key=lambda item: (priority.get(str(item[0]), 10_000),
                                  str(item[0])))
            out: dict[str, Any] = {}
            truncated = len(items) > 18
            for key, item in items[:18]:
                child, clipped = cls._project_inspection_value(
                    item, depth=depth + 1)
                out[str(key)] = child
                truncated = truncated or clipped
            return out, truncated
        if isinstance(value, (list, tuple)):
            out = []
            truncated = len(value) > 6
            for item in value[:6]:
                child, clipped = cls._project_inspection_value(
                    item, depth=depth + 1)
                out.append(child)
                truncated = truncated or clipped
            return out, truncated
        text = str(value)
        return (text if len(text) <= 240 else text[:239] + "…",
                len(text) > 240)

    @staticmethod
    def _inspection_json_bytes(value: Any) -> int:
        return len(json.dumps(
            value, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), default=str).encode("utf-8"))

    @staticmethod
    def _goal_transition_fields(goal: dict, result: dict,
                                step: int) -> tuple[dict[str, Any], str]:
        action = result.get("action")
        state = result.get("next_state")
        fields: dict[str, Any] = {
            "last_decision": {
                "step": step, "action": action, "next_state": state,
                "task_id": result.get("task_id"),
                "recovered": result.get("recovered")},
        }
        if action == "submit_task" and result.get("task_id"):
            fields["task_count"] = int(goal.get("task_count", 0)) + 1
            fields["current_task_id"] = result.get("task_id")
            if (result.get("result") or {}).get("ld_handoff_upgrade"):
                handoffs = list(goal.get("handoff_task_ids") or [])
                if result.get("task_id") not in handoffs:
                    handoffs.append(result.get("task_id"))
                fields["handoff_task_ids"] = handoffs
            status = "waiting" if state == "task_submitted" else "needs_human"
        elif action == "submit_task":
            status = "needs_human"
        elif action == "wait":
            status = {"task_verified": "active",
                      "waiting": "waiting"}.get(state, "needs_human")
        elif action == "finish":
            status = "completed" if state == "finished" else "needs_human"
        elif action == "request_human":
            status = "needs_human"
        else:  # inspect or failed model decision
            status = "active" if state == "inspection_complete" else "needs_human"
        fields["status"] = status
        return fields, status

    def _goal_context(self, goal: dict, goal_store, goal_ref: str,
                      budget: "_GoalBudget") -> dict[str, Any]:
        """What the model is told about the goal's own progress.

        Task truth is re-read from the Ledger on every decision (never from
        the goal row alone), so a restart after a crash between enqueue and
        the goal-row update still shows the existing WorkItem to the model.
        Budgets are shown as the *goal-level* caps (per-call quanta are a
        scheduling detail the model cannot spend anyway), plus the remaining
        amounts so the model can pace itself.
        """
        service = self._tools.service
        goal_tasks = []
        for task in service.store.all():
            if (task.get("metadata") or {}).get("ld_goal_ref") != goal_ref:
                continue
            goal_tasks.append(task)
        goal_tasks.sort(key=lambda t: t.get("created_at") or 0)
        current_task = None
        current_id = goal.get("current_task_id")
        if current_id:
            try:
                status = self._tools.get_task_status(current_id)
                current_task = {key: status.get(key) for key in (
                    "task_id", "state", "verdict", "queue_status",
                    "attention_flags")}
                receipts = service.context_update_receipts(current_id)
                current_task["context_updates_completed"] = bool(receipts)
            except KeyError:
                current_task = None
        completed = [
            {"task_id": t.get("task_id"), "verdict": t.get("verdict"),
             "title": t.get("title")}
            for t in goal_tasks if t.get("verdict") == "verified"]
        history = goal_store.decisions(goal.get("goal_id"), limit=500) \
            if goal.get("goal_id") else []
        last_step = None
        resumed_after = False
        for item in reversed(history):
            if item.get("state") != "committed":
                continue
            outcome = item.get("outcome") or {}
            if outcome.get("action") == "human_resume":
                # The owner only said "continue"; the model still needs to
                # know what stopped the goal before that.
                resumed_after = True
                continue
            last_step = {key: outcome.get(key) for key in (
                "action", "next_state", "task_id", "blocking_reasons",
                "decision_source")}
            last_step["step"] = item["step"]
            last_step["human_resumed_after_this_step"] = resumed_after
            # Control-plane refusal text is shown only to a model that is
            # authorized for the goal's (local) domain — which is the only
            # model the coordinator ever calls for a local goal.
            if "local" in self._model_domains:
                last_step["reason"] = outcome.get("reason")
                # The bounded inspection snapshot may carry local-domain
                # project content (progress narratives, task titles); the same
                # authorization gate applies before it enters model input.
                if outcome.get("inspection_result"):
                    last_step["inspection_result"] = outcome["inspection_result"]
            break
        return {
            "status": goal.get("status"),
            "decision_count": goal.get("decision_count", 0),
            "human_resume_count": goal.get("resume_count", 0),
            "task_count": goal.get("task_count", 0),
            "max_decisions": budget.lifetime_decisions,
            "max_tasks": budget.lifetime_tasks,
            "decisions_remaining": max(
                0, budget.lifetime_decisions
                - int(goal.get("model_decision_count", 0))),
            "tasks_remaining": max(
                0, budget.lifetime_tasks - int(goal.get("task_count", 0))),
            "current_task": current_task,
            "last_step": last_step,
            "completed_tasks": completed,
            "all_goal_tasks": [
                {"task_id": t.get("task_id"), "verdict": t.get("verdict"),
                 "state": t.get("state")} for t in goal_tasks],
            "instruction": (
                "Continue this goal. Tasks already submitted for it are listed "
                "in all_goal_tasks; never resubmit work that already exists — "
                "wait on it, or submit the next distinct task. A task verdict "
                "'verified' is the control plane's independent acceptance of "
                "that task's declared assertions; you cannot run tests yourself "
                "and must not request a human merely to re-check a verified "
                "task. When every part of the goal is covered by verified tasks, "
                "finish with those task ids as evidence. Use request_human only "
                "for a genuine blocker (rejected/inconclusive verdict, approval "
                "needed, conflicting requirements)."),
        }

    def _make_goal_submit_executor(self, *, project_id: str, goal_ref: str,
                                   goal: dict, max_tasks: int, goal_id: str,
                                   step: int, goal_store, lease: "_GoalLease",
                                   replay: bool):
        """Two-phase, idempotent submission for one goal step.

        1. the validated decision is persisted as a ``pending`` step (skipped
           on replay: it already is);
        2. the lease is renewed under its fencing token right before the side
           effect, so a holder that lost the goal cannot submit;
        3. the submission uses the system-generated key for (goal, step), never
           the model's key, so any retry or takeover of this step converges on
           one WorkItem.

        The model only describes the next task.  When an earlier task of the
        same goal is already verified, the control plane — not the model —
        submits the new task as a session handoff with a reachable checkpoint
        of that task's accepted code.
        """
        step_key = step_idempotency_key(goal_id, step)

        def executor(decision: LDDecision, ref: str) -> dict:
            if int(goal.get("task_count", 0)) + 1 > max_tasks:
                raise RuntimeError(f"goal task budget exhausted ({max_tasks})")
            self._hook("after_model_decision")
            if not replay:
                goal_store.begin_step(goal_id, step, decision.to_dict(), lease.token)
            self._hook("after_begin_step")
            lease.renew_or_raise()
            params = dict(decision.parameters)
            params["idempotency_key"] = step_key
            context_prereqs, task_prereqs = self._split_task_prerequisites(
                project_id, ref, params.get("prerequisites") or [])
            params["prerequisites"] = context_prereqs
            prior = self._prior_verified_task(project_id, ref)
            if prior:
                record = self._tools.submit_goal_handoff(
                    decision.project_id or "", prior["task_id"], params["task"],
                    assertions=params.get("assertions") or [],
                    idempotency_key=step_key,
                    title=params.get("title") or "",
                    tags=params.get("tags") or (),
                    prerequisites=context_prereqs,
                    require_verified_constraints=bool(
                        params.get("require_verified_constraints")),
                    target_workspace_id=params.get("workspace_id"),
                    timeout_s=int(params.get("timeout_s") or 900),
                    checkpoint_mode="reachable",
                    require_checkpoint=True,
                    metadata={"submitted_by": "ld", "ld_stage": "m4-b",
                              "ld_goal_ref": ref, "ld_goal_id": goal_id,
                              "ld_goal_step": step,
                              "ld_task_prerequisites": task_prereqs})
                out = dict(record)
                out["ld_handoff_upgrade"] = True
            else:
                out = self._tools.submit_project_task(
                    decision.project_id or "", **params, goal_ref=ref)
            self._hook("after_execute")
            return out
        return executor

    def _split_task_prerequisites(self, project_id: str, goal_ref: str,
                                  prerequisites) -> tuple[list[str], list[str]]:
        """Resolve prerequisites that name WorkItems against the Ledger.

        A context prerequisite is a verified Project Context entry; a model may
        instead name an earlier task.  Such a task-id prerequisite is satisfied
        only when that WorkItem is ``verified`` and belongs to this goal (same
        project and goal_ref) — the Ledger verdict is the authority.  Anything
        else fails closed.  Non-task prerequisites pass through unchanged.
        """
        store = self._tools.service.store
        context_prereqs: list[str] = []
        task_prereqs: list[str] = []
        for item in prerequisites:
            record = store.get(item)
            if not record:
                context_prereqs.append(item)
                continue
            if (record.get("project_id") != project_id
                    or (record.get("metadata") or {}).get("ld_goal_ref") != goal_ref):
                raise ValueError(
                    f"prerequisite task {item} does not belong to this goal")
            if record.get("verdict") != "verified":
                raise ValueError(
                    f"prerequisite task {item} is not verified "
                    f"(verdict={record.get('verdict')})")
            task_prereqs.append(item)
        return context_prereqs, task_prereqs

    def _prior_verified_task(self, project_id: str, goal_ref: str) -> dict | None:
        service = self._tools.service
        candidates = [
            task for task in service.store.all()
            if task.get("project_id") == project_id
            and (task.get("metadata") or {}).get("ld_goal_ref") == goal_ref
            and task.get("verdict") == "verified"]
        if not candidates:
            return None
        candidates.sort(key=lambda t: t.get("created_at") or 0)
        return candidates[-1]

    def _goal_report(self, goal_id: str, project_id: str, goal_ref: str, goal_store,
                     last_result: dict | None, reason: str) -> dict[str, Any]:
        """Final/interim report scoped to exactly this goal's WorkItems.

        Membership is the exact ``ld_goal_ref`` of this goal (never "any LD
        task in the project"); every verdict is read from the Ledger.
        """
        goal = goal_store.get(goal_id) or {}
        decisions = goal_store.decisions(goal_id, limit=500)
        service = self._tools.service
        goal_tasks = sorted(
            ({"task_id": t.get("task_id"), "title": t.get("title"),
              "state": t.get("state"), "verdict": t.get("verdict"),
              "handoff_source": (t.get("metadata") or {}).get("source_work_item_id"),
              "checkpoint_ref": (t.get("metadata") or {}).get("checkpoint_ref"),
              "created_at": t.get("created_at")}
             for t in service.store.all()
             if t.get("project_id") == project_id
             and (t.get("metadata") or {}).get("ld_goal_ref") == goal_ref),
            key=lambda t: t.get("created_at") or 0)
        steps = [d["step"] for d in decisions]
        return {
            "goal_id": goal_id,
            "goal_ref": goal_ref,
            "project_id": project_id,
            "status": goal.get("status"),
            "stop_reason": reason,
            "last_step_reason": next(
                (d["outcome"].get("reason") for d in reversed(decisions)
                 if d.get("state") == "committed" and d["outcome"].get("reason")), None),
            "decision_count": goal.get("decision_count"),
            "model_decision_count": goal.get("model_decision_count"),
            "human_resume_count": goal.get("resume_count"),
            "task_count": goal.get("task_count"),
            "current_task_id": goal.get("current_task_id"),
            "handoff_task_ids": goal.get("handoff_task_ids") or [],
            "goal_tasks": goal_tasks,
            "verified_tasks": [t for t in goal_tasks if t.get("verdict") == "verified"],
            "history_contiguous": steps == list(range(1, len(steps) + 1)),
            "pending_steps": [d["step"] for d in decisions if d.get("state") == "pending"],
            "last_result": last_result,
            "decision_history": [
                {"step": d["step"],
                 "state": d.get("state"),
                 "action": d["outcome"].get("action") or d["decision"].get("action"),
                 "next_state": d["outcome"].get("next_state"),
                 "task_id": d["outcome"].get("task_id"),
                 "recovered": d["outcome"].get("recovered")}
                for d in decisions],
        }
