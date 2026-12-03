"""Observation, verification, lost-process assessment, recovery, and summaries."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from adapters.base import (
    ArtifactAssertion,
    TaskSnapshot,
    TaskState,
    UnsupportedOperation,
    Verdict,
)
from controlplane.storage.schema import SessionBindingError
from controlplane.verify import (
    check_all,
    side_effects,
    verdict_for,
    worktree_fingerprint,
)

from .helpers import (
    CONTEXT_EVENT_SCAN_LIMIT,
    DISPATCH_CLAIM_LEASE_S,
    _context_update_signature,
    merge_warnings,
    side_effect_warnings,
    track_side_effects,
)


class _ReconcileMixin:
    # ------------------------------------------------------------------ #
    # M2 project context update loop
    # ------------------------------------------------------------------ #
    def update_project_context(self, task_id: str) -> dict:
        """Explicitly replay the deterministic M2 update for one task."""
        task = self.store.get(task_id)
        if not task:
            raise KeyError(f"no work item {task_id}")
        return self._sync_project_context(task)

    def reconcile_project_context_updates(self, *, limit: int = 100) -> dict:
        """Retry terminal tasks left between verdict commit and M2 receipt commit."""
        return self.context_updates.reconcile_pending(limit=limit)

    def reconcile_handoff_checkpoints(self, *, limit: int = 50) -> dict:
        """Retry/verify protective checkpoint refs of queued handoffs.

        The recovery half of the checkpoint readiness gate: everything needed
        (WorkItem id, checkpoint SHA, target root) is in the durable row, so a
        process that died between "row written" and "ref written" converges on
        the next sweep instead of leaving an unreachable handoff behind.
        """
        from controlplane.handoff import reconcile_handoff_checkpoints
        return reconcile_handoff_checkpoints(self.store, limit=limit)

    def _sync_project_context(self, task: dict) -> dict:
        """Apply the M2 context update once, recording one success event.

        ``ProjectContextUpdateLoop.process_task`` is idempotent by receipt, so a
        terminal task can be (and routinely is) observed again by every refresh
        sweep.  Those replays returned the *same* completed receipts, and the
        previous implementation appended one ``project_context_updated`` event
        per replay: a single WorkItem accumulated ~75 identical success events.

        The event is therefore gated on a deterministic receipt signature
        (attempt + the idempotency keys and statuses that were committed):

        * first application, or a genuinely different outcome (a new attempt,
          a status that changed from ``busy``/``failed`` to ``applied``) has a
          new signature and is recorded;
        * a pure replay of an already recorded signature adds nothing;
        * a crash after the receipts committed but before this event was
          written leaves *no* event with that signature, so the next sweep still
          records it exactly once (recovery preserved).
        """
        if not task.get("project_id"):
            return {"task_id": task.get("task_id"), "status": "skipped",
                    "reason": "task is not bound to a project"}
        if task.get("verdict") not in {
                Verdict.VERIFIED.value, Verdict.REJECTED.value,
                Verdict.INCONCLUSIVE.value}:
            return {"task_id": task.get("task_id"), "status": "skipped",
                    "reason": "acceptance verdict is not terminal"}
        try:
            result = self.context_updates.process_task(task["task_id"])
        except Exception as exc:  # noqa: BLE001 - acceptance must remain durable
            self.store.append_event(task["task_id"], "project_context_update_failed", {
                "error": f"{type(exc).__name__}: {exc}",
                "note": "task verdict kept; replay update_project_context(task_id)"})
            return {"task_id": task["task_id"], "status": "failed",
                    "error": type(exc).__name__}
        updates = result.get("updates") or []
        if any(update.get("status") == "busy" for update in updates):
            # Another writer holds the claim.  Nothing was committed, so there is
            # no outcome to record; the next sweep retries.
            return result
        signature = _context_update_signature(result)
        if self._context_update_event_recorded(task["task_id"], signature):
            return {**result, "event": "already_recorded", "signature": signature}
        self.store.append_event(task["task_id"], "project_context_updated", {
            "status": result.get("status"),
            "attempt_id": result.get("attempt_id"),
            "evidence_ref": result.get("evidence_ref"),
            "signature": signature,
            "updates": [
                {"status": update.get("status"),
                 "entry_id": update.get("entry_id"),
                 "idempotency_key": update.get("idempotency_key")}
                for update in updates],
        })
        return {**result, "event": "recorded", "signature": signature}

    def _context_update_event_recorded(self, task_id: str, signature: str) -> bool:
        """True when this exact update outcome already has a success event."""
        for event in self.store.events(task_id, limit=CONTEXT_EVENT_SCAN_LIMIT):
            if event.get("type") != "project_context_updated":
                continue
            payload = event.get("payload") or {}
            if payload.get("signature") == signature:
                return True
        return False

    # ------------------------------------------------------------------ #
    # refresh: two independent paths
    # ------------------------------------------------------------------ #
    def refresh_known_jobs(self, timeout_s: float = 20.0) -> dict:
        """High-frequency path: one query per ledger job, partial success allowed.

        A failed/timeout query is an *observation anomaly*, never evidence that the
        task died (`lost` needs independent process/state evidence).
        """
        updated, anomalies = [], []
        terminal_states = {state.value for state in TaskState if state.terminal}
        for task in self.store.all():
            if not self._belongs_to_adapter(task):
                continue
            jid = task.get("worker_job_id")
            if not jid:
                continue
            # Once a terminal observation has been persisted, repeatedly polling
            # it adds load but cannot improve the acceptance verdict. A manual
            # operator refresh can be added separately if a worker violates
            # terminal-state stability.
            if task.get("state") in terminal_states:
                continue
            try:
                try:
                    snap = self.adapter.get_task(jid, timeout_s=timeout_s)
                except TypeError:            # adapter without a timeout parameter
                    snap = self.adapter.get_task(jid)
            except Exception as exc:  # noqa: BLE001
                anomalies.append(self._note_observation_failure(task, exc))
                continue
            patch = self._snapshot_patch(task["task_id"], snap)
            if patch["state"] == TaskState.LOST.value:
                patch = self._confirm_lost(task, snap, patch)
            saved = self._save_snapshot(task["task_id"], snap, patch=patch)
            context_update = self._sync_project_context(saved)
            item = {"task_id": task["task_id"], "worker_job_id": jid,
                    "state": patch["state"], "verdict": patch["verdict"]}
            if context_update.get("status") != "skipped":
                item["context_update"] = context_update
            updated.append(item)
        context_updates = self.reconcile_project_context_updates()
        return {"updated": updated, "anomalies": anomalies,
                "ok": len(anomalies) == 0, "checked": len(updated) + len(anomalies),
                "context_updates": context_updates}

    def discover_orphan_jobs(self) -> dict:
        """Low-frequency full scan. Failure here must not disturb known tasks."""
        try:
            rec = self.adapter.reconcile()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                    "note": "full scan failed; known-task state left untouched"}
        worker_ids = {j.get("id") for j in rec["jobs"]}
        known = {t.get("worker_job_id") for t in self.store.all()
                 if t.get("worker_job_id") and self._belongs_to_adapter(t)}
        orphans = sorted(worker_ids - known)
        vanished = []
        terminal_states = {state.value for state in TaskState if state.terminal}
        for task in self.store.all():
            if not self._belongs_to_adapter(task):
                continue
            jid = task.get("worker_job_id")
            if not jid:
                continue
            if jid in worker_ids:
                # Misses must be consecutive. A single successful scan resets
                # the counter instead of letting old failures accumulate until
                # a healthy task is incorrectly declared lost.
                metadata = task.get("metadata") or {}
                if metadata.get("scan_misses"):
                    self.store.update(task["task_id"],
                                      metadata={**metadata, "scan_misses": 0})
                continue
            # A worker may garbage-collect terminal jobs. Their accepted terminal
            # observation remains authoritative; disappearance is not a new lost
            # running task.
            if task.get("state") in terminal_states:
                continue
            misses = int((task.get("metadata") or {}).get("scan_misses", 0)) + 1
            self.store.update(task["task_id"],
                              metadata={**(task.get("metadata") or {}), "scan_misses": misses})
            if misses < 2:
                vanished.append({"task_id": task["task_id"], "job": jid, "misses": misses,
                                 "action": "pending second scan"})
                continue
            # Two consecutive misses are NOT proof of death on their own: the
            # process may still be executing. Only independent liveness evidence
            # (a dead pid) may conclude `lost`; otherwise the task becomes
            # suspected_lost and keeps occupying its concurrency slot (review P0).
            patch, outcome = self._assess_lost(
                task, jid, "job id absent from two consecutive full scans")
            vanished.append({"task_id": task["task_id"], "job": jid, "misses": misses,
                             "action": outcome})
        return {"ok": True, "total": len(rec["jobs"]), "orphans": orphans[:20],
                "orphan_count": len(orphans), "vanished": vanished}

    def refresh(self, timeout_s: float = 20.0) -> dict:
        """Known jobs first (cheap, partial), then a best-effort orphan scan."""
        known = self.refresh_known_jobs(timeout_s=timeout_s)
        scan = self.discover_orphan_jobs()
        return {"known_jobs": known, "orphan_scan": scan, "tasks": self.summary()}

    def _note_observation_failure(self, task: dict, exc: Exception) -> dict:
        count = int((task.get("metadata") or {}).get("observe_failures", 0)) + 1
        self.store.update(task["task_id"],
                          metadata={**(task.get("metadata") or {}),
                                    "observe_failures": count,
                                    "last_observe_error": f"{type(exc).__name__}"})
        self.store.append_event(task["task_id"], "observation_failed",
                                {"error": f"{type(exc).__name__}: {exc}", "count": count})
        return {"task_id": task["task_id"], "error": f"{type(exc).__name__}",
                "count": count, "state_unchanged": True}

    def _confirm_lost(self, task: dict, snap: TaskSnapshot, patch: dict) -> dict:
        """Adapter says lost: demand independent evidence before accepting it.

        Review P0: a missing pid or an unavailable probe is *uncertainty*, not
        proof of death. In that case the item keeps its previous state and stays
        `suspected_lost` — capacity is not released and no retry is authorised.
        """
        alive = self._process_alive(snap.pid)
        if alive is False:
            return patch
        # cannot prove death: keep the previous state, record the doubt
        prev = task.get("state") or TaskState.UNKNOWN.value
        warning = (f"LOST_UNCONFIRMED: adapter reports lost but pid={snap.pid} "
                   f"alive={alive}; kept as suspected_lost, capacity not released")
        self.store.update(task["task_id"],
                          metadata={**(task.get("metadata") or {}),
                                    "suspected_lost": True},
                          warnings=list(task.get("warnings") or []) + [warning])
        self.store.append_event(task["task_id"], "suspected_lost",
                                {"pid": snap.pid, "alive": alive,
                                 "source": "adapter_report"})
        return {**patch, "state": prev,
                "verdict": task.get("verdict") or Verdict.PENDING.value,
                "queue_status": "running",
                "warnings": list(patch.get("warnings") or []) + [warning]}

    def _process_alive(self, pid: int | None) -> bool | None:
        """Independent liveness evidence (never from a failed query).

        Three-state contract (review P0, T27):
          True  -> the OS confirms the process is alive.
          False -> reliable evidence the process is dead.
          None  -> cannot tell (no pid, no probe, probe raised, probe returned
                   None). ``None`` must never be coerced to ``False``: doing so
                   turns "unknown" into "proven dead", which releases the
                   concurrency slot and authorises a blind retry.
        """
        probe = getattr(self.adapter, "pid_alive", None)
        if not callable(probe) or not pid:
            return None
        try:
            answer = probe(pid)
        except Exception:  # noqa: BLE001
            return None
        if answer is None:
            return None
        return bool(answer)

    def _assess_lost(self, task: dict, jid: str | None, reason: str,
                     *, snap_pid: int | None = None) -> tuple[dict, str]:
        """Unified lost verdict (review P0): absence is doubt, death is proven.

        Returns ``(patch, outcome)`` where outcome is either ``lost`` (independent
        evidence: the process is dead) or ``suspected_lost`` (no evidence: state
        kept, concurrency slot retained, human resolution required).
        """
        pid = snap_pid if snap_pid is not None else task.get("pid")
        alive = self._process_alive(pid)
        if alive is False:
            patch = self._mark_lost(task, jid, f"{reason}; pid={pid} confirmed dead")
            return patch, "lost"
        metadata = {**(task.get("metadata") or {}),
                    "suspected_lost": True, "suspected_lost_reason": reason}
        self.store.update(
            task["task_id"], metadata=metadata,
            warnings=list(task.get("warnings") or []) + [
                f"SUSPECTED_LOST: {reason}; pid={pid} alive={alive}; state kept, "
                "capacity NOT released, human resolution required"])
        self.store.append_event(task["task_id"], "suspected_lost",
                                {"worker_job_id": jid, "reason": reason,
                                 "pid": pid, "alive": alive})
        return {}, "suspected_lost"

    def _mark_lost(self, task: dict, jid: str, reason: str) -> dict:
        patch = {"state": TaskState.LOST.value, "verdict": Verdict.REJECTED.value,
                 "queue_status": "complete",
                 "warnings": list(task.get("warnings") or []) + [f"LOST: {reason}"]}
        saved = self.store.update(task["task_id"], **patch)
        self.store.append_event(task["task_id"], "lost", {"worker_job_id": jid, "reason": reason})
        self._sync_project_context(saved)
        return patch

    def recover_inflight(self, *, lease_ttl_s: float = DISPATCH_CLAIM_LEASE_S) -> dict:
        """Close the crash window between "intent persisted" and "job id stored".

        Any work item still `queued` with no worker job id means we died after
        writing intent (possibly after the POST). Treat it exactly like
        dispatch_unknown: reject blind re-dispatch, require resolve_dispatch().

        Review P1 (multi-runtime race): an item claimed by another runtime less
        than `lease_ttl_s` ago may simply be mid-POST right now. Such claims are
        skipped; only claims that are provably expired (or unowned) are recovered,
        so a starting runtime can no longer flip another instance's live dispatch
        to `dispatch_unknown`.
        """
        recovered, skipped = [], []
        now = time.time()
        for task in self.store.all():
            if not self._belongs_to_adapter(task):
                continue
            if task.get("worker_job_id") or task.get("state") != TaskState.QUEUED.value:
                continue
            # Legitimately enqueued work has not crossed the dispatch boundary.
            # Only a claimed/immediate intent with no job handle is ambiguous.
            if task.get("queue_status") in ("ready", "needs_approval"):
                continue
            owner = task.get("dispatch_claim_owner")
            claimed_at = float(task.get("dispatch_claimed_at") or 0)
            if owner and (now - claimed_at) < lease_ttl_s:
                skipped.append({"task_id": task["task_id"], "owner": owner,
                                "claim_age_s": round(now - claimed_at, 1)})
                continue
            self.store.update(
                task["task_id"], state=TaskState.DISPATCH_UNKNOWN.value,
                queue_status="needs_human",
                dispatch_claim_owner=None, dispatch_claimed_at=None,
                warnings=list(task.get("warnings") or []) +
                ["DISPATCH_INFLIGHT_AT_RESTART: intent was persisted but no job id; "
                 "run resolve_dispatch() before any new attempt"])
            self.store.append_event(task["task_id"], "recovered_inflight",
                                    {"owner": owner,
                                     "claim_age_s": round(now - claimed_at, 1)})
            recovered.append(task["task_id"])
        return {"recovered": recovered, "count": len(recovered),
                "skipped_active_claims": skipped}

    def _belongs_to_adapter(self, task: dict) -> bool:
        """Route only this Adapter's work; legacy rows without a name stay local."""
        adapter = task.get("adapter") or (task.get("metadata") or {}).get("adapter")
        return not adapter or adapter == self.adapter.name

    def _snapshot_patch(self, task_id: str, snap: TaskSnapshot) -> dict:
        # task_id is passed explicitly: after an adapter/plane restart the adapter
        # has no in-memory job->task map, so `snap.task_id` degrades to the worker
        # job id and assertions/baseline would silently be lost (review P0-1).
        rec = self.store.get(task_id) or {}
        assertions = [ArtifactAssertion(**a) for a in rec.get("assertions") or []]
        baseline = rec.get("baseline") or {}

        # Agent tasks run inside a git worktree: artifacts must be verified there,
        # not in the (possibly stale) main checkout.
        wt = snap.worktree or rec.get("worktree")
        in_worktree = bool(wt) and Path(wt).exists()
        observed_cwd = snap.cwd or rec.get("cwd")
        eval_cwd = wt if in_worktree else observed_cwd
        eval_baseline = baseline
        if in_worktree and baseline:
            eval_baseline = {**baseline, "cwd": wt, "status": "",
                             "siblings": {}}  # peer worktrees are isolated by construction

        results = check_all(eval_cwd, assertions, eval_baseline) if eval_cwd else []
        violations: list[dict] = []
        if observed_cwd:
            declared = [a.target for a in assertions if a.kind in ("file_exists", "file_contains")]
            # In worktree isolation, sibling repos under the same parent directory
            # may legitimately be modified by concurrent tasks; still verify the
            # main checkout (`observed_cwd`) so worktree escape is caught.
            side_effect_baseline = (
                {**baseline, "siblings": {}} if (in_worktree and baseline) else baseline
            )
            violations += side_effects(observed_cwd, side_effect_baseline, allowed_paths=declared,
                                       allowed_prefixes=(".codebuddy/",))
        verdict = verdict_for(snap.state, snap.state is not TaskState.UNKNOWN, results, violations)

        patch = {
            "state": snap.state.value,
            "verdict": verdict.value,
            "queue_status": self._queue_status_for(snap.state),
            # Session/worktree/checkpoint fields are provenance.  Some Workers
            # omit them from later/terminal snapshots; absence is not evidence
            # that an already observed identity disappeared.
            "session_id": snap.session_id or rec.get("session_id"),
            "pid": snap.pid,
            "worktree": snap.worktree or rec.get("worktree"),
            "branch": snap.branch or rec.get("branch"),
            "head_commit": snap.commit or rec.get("head_commit"),
            "detail": snap.detail,
            "started_at": snap.started_at,
            "finished_at": snap.finished_at,
            "artifacts": self.adapter.collect_artifacts(snap.worker_job_id or snap.task_id),
            "assertion_results": results,
            "worker_metadata": snap.metadata,
        }
        # Adapter-side warnings are facts about the attempt (e.g. the Worker was
        # refused a tool because no approval prompt can be answered). They must
        # reach the Ledger, otherwise the only visible outcome is "succeeded"
        # plus missing artifacts, which hides the actual cause from the operator.
        incoming_warnings = [str(w) for w in (snap.warnings or [])]
        # Repeated observation of the same unchanged violation must not re-append
        # the same line (see ``side_effect_warnings``); a genuinely new violation
        # still changes the fingerprint and is added. ``warnings`` stays
        # append-only, so the current-vs-resolved split is recorded separately.
        live_side_effects = side_effect_warnings(violations)
        if live_side_effects:
            incoming_warnings += live_side_effects
        if incoming_warnings:
            patch["warnings"] = merge_warnings(rec.get("warnings"), incoming_warnings)
        metadata = rec.get("metadata") or {}
        if (live_side_effects or (metadata.get("side_effect_state") or {}).get("live")):
            metadata = {**metadata,
                        "side_effect_state": track_side_effects(
                            metadata.get("side_effect_state"), live_side_effects)}
            patch["metadata"] = metadata
        # Pin the exact code state acceptance verified (first verified
        # observation only).  A later handoff may hand over this state and
        # nothing else; any change after acceptance blocks the handoff.
        if (verdict is Verdict.VERIFIED and in_worktree
                and not metadata.get("acceptance_snapshot")):
            fingerprint = worktree_fingerprint(wt)
            if fingerprint is not None:
                patch["metadata"] = {**metadata, "acceptance_snapshot": fingerprint}
        return patch

    def _save_snapshot(self, task_id: str, snap: TaskSnapshot, *,
                       patch: dict | None = None) -> dict:
        """Persist a Snapshot and register its real Session observation.

        All Snapshot write paths go through this helper so restart recovery,
        refresh, cancel and resume cannot update ``work_items.session_id`` while
        leaving the project Session Registry stale.

        The registry binding is attempted *before* the WorkItem write.  On
        success both stores agree on the session identity.  On conflict the
        WorkItem keeps its previously persisted session_id (which matches the
        immutable registry binding), so the two views never diverge; the
        conflict is escalated to ``needs_human`` and the event is attributed to
        the Attempt the Snapshot actually came from.
        """
        rec = self.store.get(task_id) or {}
        patch = patch if patch is not None else self._snapshot_patch(task_id, snap)
        if not rec.get("project_id") or not snap.session_id:
            return self.store.update(task_id, **patch)

        try:
            self.store.observe_session_reference(
                work_item_id=task_id,
                worker_job_id=snap.worker_job_id or "",
                node_id=self.node_id,
                worker_instance_id=self.worker_instance_id,
                adapter=self.adapter.name,
                session_id=snap.session_id)
        except SessionBindingError as exc:
            # Never let a conflicting snapshot's session_id overwrite the
            # WorkItem identity: drop it from the patch so the WorkItem keeps
            # the registry-immutable first binding.
            patch = {key: value for key, value in patch.items()
                     if key != "session_id"}
            saved = self.store.update(task_id, **patch)
            source = self.store.attempt_for_worker_job(snap.worker_job_id or "")
            self.store.append_event(task_id, "session_binding_conflict", {
                "worker_job_id": snap.worker_job_id,
                "session_id": snap.session_id,
                "error": f"{type(exc).__name__}: {exc}",
                "source_attempt_id": source["id"] if source else None,
                "source_attempt_resolved": bool(source),
            }, attempt_id=(source["id"] if source
                           else saved.get("current_attempt_id")))
            return self.store.update(
                task_id, queue_status="needs_human",
                warnings=list(saved.get("warnings") or []) + [
                    f"SESSION_BINDING_CONFLICT:{type(exc).__name__}:{exc}"])
        return self.store.update(task_id, **patch)

    @staticmethod
    def _queue_status_for(state: TaskState) -> str:
        if state.terminal:
            return "complete"
        if state in (TaskState.WAITING_FOR_APPROVAL,
                     TaskState.UNKNOWN, TaskState.DISPATCH_UNKNOWN):
            return "needs_human"
        return "running"

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    def cancel(self, task_id: str) -> dict:
        rec = self.store.get(task_id) or {}
        jid = rec.get("worker_job_id")
        if not jid:
            raise KeyError(f"no worker job for {task_id}")
        snap = self.adapter.cancel(jid)
        self.store.append_event(task_id, "cancel_requested", {"worker_job_id": jid})
        saved = self._save_snapshot(task_id, snap)
        self._sync_project_context(saved)
        return saved

    def resume(self, task_id: str) -> dict:
        """Re-attach by conversation. A new worker job becomes a new attempt."""
        self.store.assert_writable("resume")
        rec = self.store.get(task_id) or {}
        old_job = rec.get("worker_job_id")
        snap = self.adapter.resume(old_job or task_id)
        new_job = snap.worker_job_id
        self.store.append_event(task_id, "resume", {"from_job": old_job, "to_job": new_job})
        self.store.add_attempt(task_id, new_job, reason=f"resume from {old_job}")
        # The Attempt must exist before binding the Snapshot's session.
        self.store.update(task_id, worker_job_id=new_job)
        return self._save_snapshot(task_id, snap)

    def respawn(self, task_id: str) -> dict:
        self.store.assert_writable("respawn")
        rec = self.store.get(task_id) or {}
        old_job = rec.get("worker_job_id")
        snap = self.adapter.respawn(old_job or task_id)
        new_job = snap.worker_job_id
        self.store.append_event(task_id, "respawn", {"from_job": old_job, "to_job": new_job})
        if new_job and new_job != old_job:
            self.store.add_attempt(task_id, new_job, reason=f"respawn from {old_job}")
        self.store.update(task_id, worker_job_id=new_job or old_job)
        return self._save_snapshot(task_id, snap)


    # ------------------------------------------------------------------ #
    def summary(self) -> dict:
        """The Foreman-facing view: one structured call, no per-task window."""
        tasks = self.store.all()
        counts: dict[str, int] = {}
        for t in tasks:
            counts[t.get("state", "unknown")] = counts.get(t.get("state", "unknown"), 0) + 1

        waiting = [t for t in tasks if t.get("state") == TaskState.WAITING_FOR_APPROVAL.value]
        rejected = [t for t in tasks if t.get("verdict") == Verdict.REJECTED.value]
        running = [t for t in tasks if t.get("state") in
                   (TaskState.RUNNING.value, TaskState.STARTING.value, TaskState.QUEUED.value)]
        verified = [t for t in tasks if t.get("verdict") == Verdict.VERIFIED.value]
        inconclusive = [t for t in tasks if t.get("verdict") == Verdict.INCONCLUSIVE.value]
        unknown_dispatch = [t for t in tasks
                            if t.get("state") == TaskState.DISPATCH_UNKNOWN.value]
        queued = [t for t in tasks if t.get("queue_status") == "ready"]
        queue_approvals = [t for t in tasks if t.get("queue_status") == "needs_approval"]
        suspected_lost = [t for t in tasks
                          if (t.get("metadata") or {}).get("suspected_lost")]

        next_actions = []
        if unknown_dispatch:
            next_actions.append("派发结果不确定，先 resolve_dispatch: "
                                + ", ".join(t["task_id"] for t in unknown_dispatch))
        if waiting:
            next_actions.append("等待人工审批: " + ", ".join(t["task_id"] for t in waiting))
        if rejected:
            next_actions.append("未通过验收: " + ", ".join(t["task_id"] for t in rejected))
        if inconclusive:
            next_actions.append("验收不确定（缺机读断言）: "
                                + ", ".join(t["task_id"] for t in inconclusive))
        if running:
            next_actions.append(f"{len(running)} 个任务仍在运行，稍后 refresh")
        if queued:
            next_actions.append(f"{len(queued)} 个任务已入队，等待 Runtime 派发")
        if queue_approvals:
            next_actions.append("队列任务等待审批: "
                                + ", ".join(t["task_id"] for t in queue_approvals))
        if suspected_lost:
            next_actions.append("疑似失联待人工裁决（容量未释放）: "
                                + ", ".join(t["task_id"] for t in suspected_lost))

        return {
            "generated_at": time.time(),
            "total": len(tasks),
            "ledger": {"path": str(self.store.path), "degraded": self.store.degraded},
            "counts": {
                "by_state": counts,
                "running": len(running),
                "waiting_for_approval": len(waiting),
                "verified": len(verified),
                "rejected": len(rejected),
                "inconclusive": len(inconclusive),
                "dispatch_unknown": len(unknown_dispatch),
                "queued_ready": len(queued),
                "queued_needs_approval": len(queue_approvals),
                "suspected_lost": len(suspected_lost),
            },
            "needs_human": [t["task_id"] for t in waiting],
            "tasks": [self._task_view(t) for t in tasks],
            "next_actions": next_actions,
        }

    def _task_view(self, t: dict) -> dict:
        attempts = self.store.attempts(t["task_id"])
        return {
            "task_id": t["task_id"],
            "worker_job_id": t.get("worker_job_id"),
            "attempts": [{"attempt_id": a["id"], "worker_job_id": a.get("worker_job_id"),
                          "reason": a.get("reason"), "at": a.get("created_at")}
                         for a in attempts],
            "title": t.get("title"),
            "cwd": t.get("cwd"),
            "mode": t.get("mode"),
            "isolation": t.get("isolation"),
            "adapter": t.get("adapter") or (t.get("metadata") or {}).get("adapter"),
            "project_id": t.get("project_id"),
            "queue_status": t.get("queue_status"),
            "priority": t.get("priority") or 0,
            "worktree": t.get("worktree"),
            "state": t.get("state"),
            "verdict": t.get("verdict"),
            "detail": t.get("detail"),
            "session_id": t.get("session_id"),
            "pid": t.get("pid"),
            "commit": t.get("head_commit"),
            "artifacts": t.get("artifacts") or [],
            "assertions": {r["kind"] + ":" + r["target"]: r["passed"]
                           for r in t.get("assertion_results") or []},
            "warnings": t.get("warnings") or [],
        }
