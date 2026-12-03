"""Enqueue, claim, dispatch, and uncertain-dispatch resolution for ControlPlane."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from adapters.base import (
    ArtifactAssertion,
    DispatchPolicy,
    DispatchRequest,
    TaskState,
    Verdict,
)
from controlplane.handoff import verify_checkpoint_ref
from controlplane.verify import capture_baseline

from .helpers import ApprovalRequired, DEFERRED_QUEUE_STATUSES, task_digest


class _DispatchMixin:
    # ------------------------------------------------------------------ #
    # dispatch
    # ------------------------------------------------------------------ #
    def dispatch(self, prompt: str, cwd: str, *, assertions: list[ArtifactAssertion] | None = None,
                 policy: DispatchPolicy | None = None, title: str = "",
                 idempotency_key: str = "", timeout_s: int = 900,
                 metadata: dict | None = None, priority: int = 0,
                 project_id: str | None = None) -> dict:
        """Persist intent and immediately perform one Worker dispatch."""
        self.store.assert_writable("dispatch")
        assertions = assertions or []
        cwd, project = self.resolve_project_for_cwd(cwd, project_id)
        policy = policy or self._project_policy(project) or self.policy
        risks = policy.validate()

        if idempotency_key:
            existing = self.store.by_idempotency_key(idempotency_key)
            if existing:
                out = dict(existing)
                out["deduplicated"] = True
                return out

        digest = task_digest(prompt, policy, assertions, cwd)
        approval = self._matching_approval(policy, digest, cwd, required=True)
        record = self._new_record(
            self.store.new_task_id(), prompt, cwd, assertions, policy, title,
            idempotency_key, metadata, risks, queue_status="dispatching",
            priority=priority, digest=digest,
            project_id=(project or {}).get("id"))
        record, created = self.store.create_work_item(record)
        if not created:
            out = dict(record)
            out["deduplicated"] = True
            self.store.append_event(record["task_id"], "dispatch_deduplicated_at_insert",
                                    {"key": idempotency_key})
            return out
        return self._dispatch_record(record, approval=approval, timeout_s=timeout_s)

    def enqueue(self, prompt: str, cwd: str, *,
                assertions: list[ArtifactAssertion] | None = None,
                policy: DispatchPolicy | None = None, title: str = "",
                idempotency_key: str = "", timeout_s: int = 900,
                metadata: dict | None = None, priority: int = 0,
                project_id: str | None = None,
                workspace_id: str | None = None,
                original_task: str | None = None,
                context_version: int | None = None,
                context_entry_refs: list[str] | None = None,
                digest_scope: dict | None = None,
                deferred_queue_status: str | None = None) -> dict:
        """Persist work for automatic Runtime dispatch without calling a Worker.

        The ``workspace_id`` / ``original_task`` / ``context_*`` / ``digest_scope``
        arguments are the project-centric seam (M1). They are all optional: a
        caller that omits them gets exactly the pre-M1 behaviour, including an
        unchanged ``task_digest``.

        ``deferred_queue_status`` persists the row in a status the dispatcher
        never claims (see :data:`DEFERRED_QUEUE_STATUSES`).  It exists for the
        single crash window where a WorkItem must be durable before a
        precondition can be proven (handoff checkpoint ref): without it the row
        is claimable the instant it is committed, so a failing precondition
        would still reach a Worker.
        """
        self.store.assert_writable("enqueue")
        assertions = assertions or []
        cwd, project = self.resolve_project_for_cwd(cwd, project_id)
        policy = policy or self._project_policy(project) or self.policy
        risks = policy.validate()
        if idempotency_key:
            existing = self.store.by_idempotency_key(idempotency_key)
            if existing:
                out = dict(existing)
                out["deduplicated"] = True
                return out

        # The digest must be computed over the same execution facts that
        # ``_dispatch_record`` will re-derive at dispatch time (workspace,
        # context version, handoff signature). Without this, an approval
        # granted for the enqueue-time digest never matches the dispatch-time
        # recomputation and the task can never be dispatched.
        effective_scope = digest_scope or self._digest_scope({
            "workspace_id": workspace_id,
            "context_version": context_version,
            "metadata": metadata,
        })
        digest = task_digest(prompt, policy, assertions, cwd,
                             extra_scope=effective_scope)
        approval = (self.store.valid_approval_by_digest(digest)
                    if policy.requires_approval() else None)
        queue_status = "ready" if (not policy.requires_approval() or approval) else "needs_approval"
        deferred_applied = False
        if deferred_queue_status is not None:
            if deferred_queue_status not in DEFERRED_QUEUE_STATUSES:
                raise ValueError(
                    f"unknown deferred queue status {deferred_queue_status!r}; "
                    "allowed: " + ", ".join(sorted(DEFERRED_QUEUE_STATUSES)))
            # Approval-gated work is already unclaimable; only a would-be
            # dispatchable row needs deferring.
            if queue_status == "ready":
                queue_status = deferred_queue_status
                deferred_applied = True
        record = self._new_record(
            self.store.new_task_id(), prompt, cwd, assertions, policy, title,
            idempotency_key, {**(metadata or {}), "timeout_s": timeout_s}, risks,
            queue_status=queue_status, priority=priority, digest=digest,
            project_id=(project or {}).get("id"),
            workspace_id=workspace_id, original_task=original_task,
            context_version=context_version,
            context_entry_refs=context_entry_refs)
        record, created = self.store.create_work_item(record)
        if not created:
            out = dict(record)
            out["deduplicated"] = True
            return out

        task_id = record["task_id"]
        self.store.append_event(task_id, "work_enqueued", {
            "adapter": self.adapter.name, "priority": priority,
            "queue_status": queue_status, "risk": policy.effective_risk(),
            "project_id": (project or {}).get("id"),
            "workspace_id": workspace_id,
            "context_version": context_version,
            "context_entry_refs": list(context_entry_refs or []),
            "context_injected": original_task is not None,
        })
        if queue_status == "needs_approval":
            pending = [a for a in self.store.all_approvals()
                       if a.get("digest") == digest and a.get("decision") == "pending"]
            if not pending:
                scope = {"risk": policy.effective_risk(),
                         "cwd": str(Path(cwd).resolve()), "policy": policy.to_dict(),
                         "assertions": [a.to_dict() for a in assertions]}
                self.store.request_approval(task_id, digest, scope,
                                            note="automatic queue approval request")
            self.store.append_event(task_id, "approval_required", {
                "digest": digest, "risk": policy.effective_risk(), "cwd": str(cwd)})
        out = dict(self.store.get(task_id) or record)
        out["approval_required"] = queue_status == "needs_approval"
        out["deferred_queue_status"] = (deferred_queue_status
                                       if deferred_applied else None)
        return out

    def release_deferred(self, task_id: str) -> dict:
        """Promote a deferred WorkItem to ``ready`` once its precondition holds.

        This is the only transition that makes such a row claimable, and it
        re-checks the approval gate: a row was deferred because a *different*
        precondition was unproven, not to skip approval.  It never edits the
        frozen Effective Prompt or the task digest.
        """
        self.store.assert_writable("release_deferred")
        record = self.store.get(task_id)
        if not record:
            raise KeyError(f"no work item {task_id}")
        if record.get("queue_status") not in DEFERRED_QUEUE_STATUSES:
            return record
        policy = DispatchPolicy(**(record.get("policy") or {}))
        if policy.requires_approval() and not self.store.valid_approval_by_digest(
                record.get("task_digest") or ""):
            self.store.append_event(task_id, "deferred_release_blocked", {
                "reason": "approval required before release"})
            return self.store.update(task_id, queue_status="needs_approval")
        released = self.store.update(task_id, queue_status="ready")
        self.store.append_event(task_id, "deferred_released", {
            "from": record.get("queue_status"), "to": "ready"})
        return released

    def dispatch_next(self, owner: str, concurrency_limit: int = 4) -> dict | None:
        """Atomically claim and dispatch one queued item for this Adapter."""
        self.store.assert_writable("dispatch_next")
        rec = self.store.claim_next_ready(self.adapter.name, owner, concurrency_limit)
        if not rec:
            return None
        try:
            policy = DispatchPolicy(**(rec.get("policy") or {}))
            approval = None
            if policy.requires_approval():
                approval = self.store.valid_approval_by_digest(rec.get("task_digest") or "")
                if not approval:
                    self.store.append_event(rec["task_id"], "approval_required", {
                        "digest": rec.get("task_digest"), "source": "runtime_dispatch"})
                    return self.store.update(rec["task_id"], queue_status="needs_approval",
                                             dispatch_claim_owner=None, dispatch_claimed_at=None)
            timeout_s = int((rec.get("metadata") or {}).get("timeout_s") or 900)
            return self._dispatch_record(rec, approval=approval, timeout_s=timeout_s)
        except ApprovalRequired as exc:
            self.store.append_event(rec["task_id"], "approval_required", {
                "digest": rec.get("task_digest"), "source": "reservation_race",
                "error": str(exc)})
            return self.store.update(
                rec["task_id"], queue_status="needs_approval",
                dispatch_claim_owner=None, dispatch_claimed_at=None)
        except Exception as exc:  # noqa: BLE001 - never leave a live process stuck in claimed
            self.store.append_event(rec["task_id"], "dispatch_preparation_failed", {
                "error": f"{type(exc).__name__}: {exc}", "owner": owner})
            return self.store.update(
                rec["task_id"], queue_status="needs_human",
                dispatch_claim_owner=None, dispatch_claimed_at=None,
                warnings=list(rec.get("warnings") or []) + [
                    f"DISPATCH_PREPARATION_FAILED:{type(exc).__name__}"])

    def _new_record(self, task_id: str, prompt: str, cwd: str,
                    assertions: list[ArtifactAssertion], policy: DispatchPolicy,
                    title: str, idempotency_key: str, metadata: dict | None,
                    risks: list[str], *, queue_status: str, priority: int,
                    digest: str, project_id: str | None,
                    workspace_id: str | None = None,
                    original_task: str | None = None,
                    context_version: int | None = None,
                    context_entry_refs: list[str] | None = None) -> dict:
        return {
            "task_id": task_id, "title": title or prompt[:60], "prompt": prompt,
            "cwd": cwd, "mode": policy.mode, "isolation": policy.isolation,
            "idempotency_key": idempotency_key, "policy": policy.to_dict(),
            "assertions": [a.to_dict() for a in assertions], "baseline": None,
            "state": TaskState.QUEUED.value, "verdict": Verdict.PENDING.value,
            "warnings": risks,
            "metadata": {**(metadata or {}), "adapter": self.adapter.name},
            "adapter": self.adapter.name, "queue_status": queue_status,
            "priority": priority, "task_digest": digest,
            "project_id": project_id,
            # Project-centric provenance (M1). ``prompt`` is the frozen effective
            # prompt; ``original_task`` is what the caller actually asked for.
            "workspace_id": workspace_id,
            "original_task": original_task,
            "effective_prompt": prompt if original_task is not None else None,
            "context_version": context_version,
            "context_entry_refs": list(context_entry_refs or []),
        }

    @staticmethod
    def _digest_scope(record: dict) -> dict:
        """Execution facts that must be bound into the approval digest.

        Empty for a pre-M1 task, so its digest is byte-identical to before. For a
        project task it pins the workspace and the context version: re-pointing the
        task at another workspace, or re-injecting a different context, changes the
        digest and therefore invalidates any approval granted for the old content.
        """
        scope: dict[str, Any] = {}
        if record.get("workspace_id"):
            scope["workspace_id"] = record["workspace_id"]
        if record.get("context_version") is not None:
            scope["context_version"] = record["context_version"]
        handoff = (record.get("metadata") or {}).get("handoff_signature")
        if handoff:
            scope["handoff_signature"] = handoff
        return scope

    @staticmethod
    def _project_policy(project: dict | None) -> DispatchPolicy | None:
        raw = (project or {}).get("policy") or {}
        return DispatchPolicy(**raw) if raw else None

    def _matching_approval(self, policy: DispatchPolicy, digest: str, cwd: str,
                           *, required: bool) -> dict | None:
        if not policy.requires_approval():
            return None
        approval = self.store.valid_approval_by_digest(digest)
        if approval or not required:
            return approval
        self.store.append_event("", "approval_required", {
            "digest": digest, "risk": policy.effective_risk(), "cwd": str(cwd)})
        raise ApprovalRequired(
            f"risk={policy.effective_risk()}: dispatch requires a human approval whose "
            f"digest matches this exact task ({digest}). Call approve(digest=...) first; "
            "changing the prompt/policy/assertions invalidates the approval.")

    def _handoff_checkpoint_problem(self, record: dict) -> dict | None:
        """Last-moment proof that a handoff's checkpoint is still protected.

        The submit path already refused to hand a Worker an unprotected
        checkpoint, but the dispatch path is the only place that can close the
        remaining windows: the ref may have been deleted between enqueue and
        claim, the target workspace may have been re-pointed, or the row may
        have been made ready by an older process.  Git object existence alone is
        never accepted (see :func:`controlplane.handoff.verify_checkpoint_ref`).
        """
        metadata = record.get("metadata") or {}
        if not metadata.get("handoff"):
            return None
        if (metadata.get("handoff_context") or {}).get("checkpoint") is None:
            return None
        if not metadata.get("checkpoint_ref"):
            return None
        info = verify_checkpoint_ref(record.get("cwd"), record["task_id"],
                                     metadata.get("checkpoint_ref"))
        if info["ok"]:
            return None
        return info

    def _dispatch_record(self, record: dict, *, approval: dict | None,
                         timeout_s: int) -> dict:
        """Perform one Worker dispatch with a pre-POST approval reservation."""
        task_id = record["task_id"]
        canonical_cwd, project = self.resolve_project_for_cwd(
            record["cwd"], record.get("project_id"))
        if canonical_cwd != record["cwd"]:
            record = self.store.update(task_id, cwd=canonical_cwd)
        if project:
            self.store.append_event(task_id, "project_boundary_checked", {
                "project_id": project["id"], "root": project["root"],
                "cwd": canonical_cwd})
        if record.get("workspace_id"):
            workspace = self.store.get_workspace(record["workspace_id"])
            if not workspace:
                raise ValueError(f"workspace was deleted: {record['workspace_id']}")
            if workspace.get("project_id") != record.get("project_id"):
                raise ValueError(
                    f"workspace {workspace['id']} belongs to another project")
            if not workspace.get("active"):
                raise ValueError(f"workspace is inactive: {workspace['id']}")
            if workspace.get("node_id") != self.node_id:
                raise ValueError(
                    f"workspace {workspace['id']} is on node "
                    f"{workspace.get('node_id')!r}; remote dispatch is not implemented")
        # Checkpoint readiness is re-proven here, before any attempt is created
        # or a baseline is captured, so a failing precondition cannot reach a
        # Worker and cannot hold a concurrency slot.
        checkpoint_problem = self._handoff_checkpoint_problem(record)
        if checkpoint_problem is not None:
            self.store.append_event(task_id, "dispatch_blocked_checkpoint", {
                "checkpoint_ref": (record.get("metadata") or {}).get("checkpoint_ref"),
                "error": checkpoint_problem.get("error"),
                "object_exists": checkpoint_problem.get("object_exists"),
                "ref_commit": checkpoint_problem.get("ref_commit")})
            return self.store.update(
                task_id, queue_status="checkpoint_unprotected",
                dispatch_claim_owner=None, dispatch_claimed_at=None,
                warnings=list(record.get("warnings") or []) + [
                    "CHECKPOINT_NOT_PROTECTED:"
                    + str(checkpoint_problem.get("error"))])
        policy = DispatchPolicy(**(record.get("policy") or {}))
        assertions = [ArtifactAssertion(**a) for a in record.get("assertions") or []]
        # Recompute the digest from what is *actually* about to run, including the
        # project-centric scope (workspace + context version). If the stored digest
        # no longer matches, the content was edited after approval: the recomputed
        # digest will not match the old approval, so the approval cannot be reused.
        scope = self._digest_scope(record)
        digest = task_digest(record["prompt"], policy, assertions, record["cwd"],
                             extra_scope=scope)
        stored_digest = record.get("task_digest")
        if stored_digest and stored_digest != digest:
            self.store.append_event(task_id, "dispatch_content_changed", {
                "stored_digest": stored_digest, "actual_digest": digest,
                "scope": scope,
                "note": "content or execution scope changed after approval; "
                        "the previous approval no longer applies"})
            self.store.update(task_id, task_digest=digest)
            record = self.store.get(task_id) or record
            approval = None
        if policy.requires_approval() and not approval:
            approval = self._matching_approval(policy, digest, record["cwd"], required=True)

        baseline = capture_baseline(record["cwd"], assertions)
        record = self.store.update(task_id, baseline=baseline,
                                   queue_status="dispatching",
                                   state=TaskState.QUEUED.value)

        # The attempt and approval reservation exist durably before the Worker
        # POST. One approved digest can therefore authorize at most one attempt,
        # even when several runtimes race.
        attempt = self.store.add_attempt(task_id, None, reason="dispatch")
        attempt_id = attempt["id"]
        if policy.requires_approval():
            approval = self.store.reserve_approval(digest, attempt_id)
            if not approval:
                # This attempt never dispatched anything: close it with an
                # explicit terminal state so it is not mistaken for execution
                # history when retry statistics are computed later (review P1).
                self.store.close_attempt(attempt_id, "blocked")
                self.store.update(
                    task_id, queue_status="needs_approval",
                    dispatch_claim_owner=None, dispatch_claimed_at=None,
                    warnings=list(record.get("warnings") or []) + [
                        "APPROVAL_RACE_LOST: no unreserved approval matches this digest"])
                self.store.append_event(task_id, "approval_reservation_failed", {
                    "digest": digest, "attempt_id": attempt_id,
                    "attempt_state": "blocked"})
                raise ApprovalRequired(
                    "another attempt reserved this approval, or no approved digest remains; "
                    "no Worker call was made")

        record = self.store.update(
            task_id,
            metadata={**(record.get("metadata") or {}),
                      "task_digest": digest,
                      "dispatch_attempt_id": attempt_id,
                      "approval_id": (approval or {}).get("id")})
        req = DispatchRequest(
            prompt=record["prompt"], cwd=record["cwd"], task_id=task_id,
            title=record.get("title") or "", mode=policy.mode,
            isolation=policy.isolation, assertions=assertions,
            idempotency_key=record.get("idempotency_key") or "",
            timeout_s=timeout_s,
            metadata={**(record.get("metadata") or {}),
                      "permissionMode": policy.permission_mode},
        )
        self.store.append_event(task_id, "dispatch_requested", {
            "policy": policy.to_dict(), "cwd": record["cwd"],
            "attempt_id": attempt_id, "approval_id": (approval or {}).get("id")})
        try:
            result = self.adapter.dispatch(req)
        except Exception as exc:  # noqa: BLE001 - POST outcome may be ambiguous
            self.store.append_event(task_id, "dispatch_unknown", {
                "exception": f"{type(exc).__name__}: {exc}",
                "approval_frozen": bool(approval), "attempt_id": attempt_id})
            return self.store.update(
                task_id, state=TaskState.DISPATCH_UNKNOWN.value,
                verdict=Verdict.PENDING.value, queue_status="needs_human",
                warnings=list(record.get("warnings") or []) + [
                    f"DISPATCH_UNKNOWN: adapter raised {type(exc).__name__}; no blind retry",
                    *( ["APPROVAL_FROZEN: reservation kept until dispatch is resolved"]
                       if approval else [])],
                dispatch_claim_owner=None, dispatch_claimed_at=None)

        patch: dict[str, Any] = {
            "warnings": list(record.get("warnings") or []) + list(result.warnings),
            "metadata": {**(record.get("metadata") or {}),
                         "adapter": self.adapter.name, "dispatch_raw": result.raw,
                         "task_digest": digest,
                         "approval_id": (approval or {}).get("id")},
            "dispatch_claim_owner": None, "dispatch_claimed_at": None,
        }
        if result.uncertain:
            patch.update(state=TaskState.DISPATCH_UNKNOWN.value,
                         verdict=Verdict.PENDING.value, queue_status="needs_human")
            patch["warnings"] += [
                "DISPATCH_UNKNOWN: no blind retry. Call resolve_dispatch(task_id) first; "
                "it either binds the existing job or proves none was created.",
                *( ["APPROVAL_FROZEN: reservation kept until dispatch is resolved"]
                   if approval else [])]
            self.store.mark_attempt(attempt_id, "dispatch_unknown")
            self.store.append_event(task_id, "dispatch_unknown", {
                **result.raw, "approval_frozen": bool(approval),
                "attempt_id": attempt_id})
            return self.store.update(task_id, **patch)

        if not result.accepted or not result.worker_job_id:
            released = (self.store.release_reservation(
                approval["id"], attempt_id) if approval else False)
            self.store.close_attempt(attempt_id, "aborted_before_dispatch")
            patch.update(state=TaskState.UNKNOWN.value,
                         verdict=Verdict.INCONCLUSIVE.value, queue_status="needs_human")
            self.store.append_event(task_id, "dispatch_failed", {
                **result.raw, "approval_released": released,
                "attempt_id": attempt_id, "attempt_state": "aborted_before_dispatch"})
            saved = self.store.update(task_id, **patch)
            self._sync_project_context(saved)
            return saved

        self.store.mark_attempt(attempt_id, "dispatched")
        self.store.append_event(task_id, "dispatch_accepted", {
            "worker_job_id": result.worker_job_id,
            "http": result.raw.get("dispatch_http")})
        out = self.store.update(
            task_id, worker_job_id=result.worker_job_id,
            state=TaskState.STARTING.value, queue_status="running", **patch)
        if approval:
            consumed = self.store.consume_reserved(
                approval["id"], attempt_id, result.worker_job_id)
            self.store.append_event(task_id, "approval_consumed", {
                "approval_id": approval["id"], "ok": consumed,
                "attempt_id": attempt_id, "consumed_by": result.worker_job_id})
            if not consumed:
                out = self.store.update(
                    task_id, warnings=list(out.get("warnings") or []) + [
                        "APPROVAL_CONSUMPTION_MISMATCH: reservation disappeared; audit attempt"])
        try:
            snap = self.adapter.get_task(result.worker_job_id)
        except Exception as exc:  # noqa: BLE001 - accepted job remains bound
            self.store.append_event(task_id, "observation_failed", {
                "phase": "post_dispatch", "error": f"{type(exc).__name__}: {exc}"})
            return self.store.update(
                task_id,
                warnings=list(out.get("warnings") or []) + [
                    f"POST_DISPATCH_OBSERVATION_FAILED:{type(exc).__name__}"],
                queue_status="running")
        return self._save_snapshot(task_id, snap)


    def resolve_dispatch(self, task_id: str, confirm_absent: bool = False) -> dict:
        """Try to bind a `dispatch_unknown` work item to a concrete worker job.

        Honesty rule (review P0-2): a miss only proves "not visible in this query
        window with this matcher" — the global job list is ~30s slow and SSE has no
        replay. So a miss keeps the item in `dispatch_unknown`; it never becomes
        "safe to re-dispatch" automatically. Only an explicit human/operator
        confirmation (`confirm_absent=True`) closes the uncertainty, and that
        decision is recorded as an event.
        """
        rec = self.store.get(task_id)
        if not rec:
            raise KeyError(f"no work item {task_id}")
        if rec.get("state") != TaskState.DISPATCH_UNKNOWN.value:
            return rec

        find = getattr(self.adapter, "find_job", None)
        job_id = None
        if callable(find):
            job_id = find(rec["prompt"], rec["cwd"], since=rec.get("created_at") or 0)

        if job_id:
            # Persist the recovered handle before observation, just like the
            # normal post-dispatch path. A query failure must not lose the job.
            bound = self.store.update(
                task_id, worker_job_id=job_id,
                state=TaskState.STARTING.value, queue_status="running")
            approval_id, attempt_id = self._reserved_approval_for(bound)
            consumed = None
            if approval_id and attempt_id:
                consumed = self.store.consume_reserved(approval_id, attempt_id, job_id)
            self.store.append_event(task_id, "dispatch_resolved",
                                    {"worker_job_id": job_id, "note": "job existed",
                                     "approval_consumed": consumed})
            try:
                snap = self.adapter.get_task(job_id)
            except Exception as exc:  # noqa: BLE001
                self.store.append_event(task_id, "observation_failed", {
                    "phase": "dispatch_resolution",
                    "error": f"{type(exc).__name__}: {exc}"})
                return self.store.update(
                    task_id, warnings=list(bound.get("warnings") or []) + [
                        f"POST_RESOLUTION_OBSERVATION_FAILED:{type(exc).__name__}"])
            saved = self._save_snapshot(task_id, snap)
            self._sync_project_context(saved)
            return saved

        if not confirm_absent:
            self.store.append_event(task_id, "dispatch_unresolved",
                                    {"note": "not visible in the query window; still uncertain"})
            return self.store.update(
                task_id,
                warnings=list(rec.get("warnings") or []) +
                ["DISPATCH_STILL_UNKNOWN: 未发现不等于未创建（列表有 ~30s 延迟、无事件重放）；"
                 "禁止自动重派，需人工 confirm_absent"])

        approval_id, attempt_id = self._reserved_approval_for(rec)
        released = bool(
            approval_id and attempt_id
            and self.store.release_reservation(approval_id, attempt_id))
        self.store.append_event(task_id, "dispatch_absent_confirmed", {
            "by": "operator", "note": "human confirmed no job exists",
            "approval_released": released})
        saved = self.store.update(
            task_id, state=TaskState.UNKNOWN.value, verdict=Verdict.INCONCLUSIVE.value,
            queue_status="needs_human",
            warnings=list(rec.get("warnings") or []) +
            ["DISPATCH_ABSENT_CONFIRMED_BY_OPERATOR: 人工确认未创建，允许新 attempt"])
        self._sync_project_context(saved)
        return saved

    def _reserved_approval_for(self, record: dict) -> tuple[int | None, str | None]:
        """Find reservation metadata, including ledgers written before metadata binding."""
        attempt_id = record.get("current_attempt_id")
        approval_id = (record.get("metadata") or {}).get("approval_id")
        if not approval_id and attempt_id:
            reserved = next(
                (row for row in self.store.all_approvals()
                 if row.get("reserved_by") == attempt_id and not row.get("consumed_at")),
                None)
            approval_id = (reserved or {}).get("id")
        return approval_id, attempt_id
