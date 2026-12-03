"""Human approval gate and content-digest binding for ControlPlane."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from adapters.base import (
    ArtifactAssertion,
    DispatchPolicy,
    UnsupportedOperation,
)

from .helpers import ApprovalRequired, task_digest


class _ApprovalMixin:
    # ------------------------------------------------------------------ #
    # approval gating
    # ------------------------------------------------------------------ #
    def request_approval_for(self, prompt: str, cwd: str, *,
                             assertions: list[ArtifactAssertion] | None = None,
                             policy: DispatchPolicy | None = None,
                             note: str = "",
                             project_id: str | None = None,
                             digest_scope: dict | None = None) -> dict:
        """Create a pending approval for the exact content that would be dispatched.

        ``digest_scope`` must match what :meth:`enqueue` / :meth:`dispatch` will
        bind, otherwise the approval will not match the task it was meant for.
        """
        self.store.assert_writable("request_approval")
        assertions = assertions or []
        cwd, project = self.resolve_project_for_cwd(cwd, project_id)
        policy = policy or self._project_policy(project) or self.policy
        policy.validate()
        digest = task_digest(prompt, policy, assertions, cwd,
                             extra_scope=digest_scope)
        scope = {"risk": policy.effective_risk(), "cwd": str(Path(cwd).resolve()),
                 "project_id": (project or {}).get("id"),
                 "policy": policy.to_dict(),
                 "assertions": [a.to_dict() for a in assertions]}
        if digest_scope:
            scope["execution_scope"] = dict(digest_scope)
        rec = self.store.request_approval("", digest, scope, note=note)
        return {"approval_id": rec["id"], "digest": digest, "scope": scope,
                "status": "pending"}

    def _decide(self, digest: str, decision: str, note: str,
                approval_id: int | None) -> dict:
        """Decide only a matching pending approval; spent/rejected rows stay final."""
        self.store.assert_writable(decision)
        if approval_id is not None:
            row = self.store.approval_by_id(approval_id)
            if not row:
                raise KeyError(f"no approval #{approval_id}")
            if row.get("digest") != digest:
                raise ValueError(
                    f"approval #{approval_id} is bound to another content digest")
            if row.get("consumed_at"):
                raise ValueError(f"approval #{approval_id} is already consumed")
            if row.get("decision") != "pending":
                raise ValueError(
                    f"approval #{approval_id} is already '{row.get('decision')}'")
            out = self.store.decide_approval(
                approval_id, decision, note, expect_digest=digest)
        else:
            pending = [a for a in self.store.all_approvals()
                       if a.get("digest") == digest and a.get("decision") == "pending"
                       and not a.get("consumed_at")]
            if not pending:
                raise KeyError(f"no pending approval for digest {digest}")
            out = self.store.decide_approval(
                pending[-1]["id"], decision, note, expect_digest=digest)
        if not out:
            raise ValueError(f"approval for digest {digest} is no longer pending")
        return out

    def approve(self, digest: str, note: str = "", approval_id: int | None = None) -> dict:
        """Approve exact content and release matching queued work."""
        row = self._decide(digest, "approved", note, approval_id)
        released = self.store.release_approved_queue(digest)
        self.store.append_event("", "approval_granted", {
            "digest": digest, "id": row.get("id"),
            "queued_items_released": released})
        out = dict(row)
        out["queued_items_released"] = released
        return out

    def deny(self, digest: str, note: str = "", approval_id: int | None = None) -> dict:
        row = self._decide(digest, "rejected", note, approval_id)
        self.store.append_event("", "approval_denied", {
            "digest": digest, "id": row.get("id")})
        return row

    def dispatch_approved(self, prompt: str, cwd: str, *, assertions=None,
                          policy: DispatchPolicy | None = None, title: str = "",
                          idempotency_key: str = "", timeout_s: int = 900,
                          metadata: dict | None = None, priority: int = 0,
                          project_id: str | None = None,
                          approved_by: str = "harness") -> dict:
        """Auditable test helper: request, approve, then dispatch exact content."""
        assertions = assertions or []
        req = self.request_approval_for(
            prompt, cwd, assertions=assertions, policy=policy,
            project_id=project_id, note=f"approved_by={approved_by}")
        self.approve(req["digest"], note=f"approved_by={approved_by}",
                     approval_id=req["approval_id"])
        return self.dispatch(
            prompt, cwd, assertions=assertions, policy=policy, title=title,
            idempotency_key=idempotency_key, timeout_s=timeout_s,
            metadata=metadata, priority=priority, project_id=project_id)

    # ------------------------------------------------------------------ #

    def request_approval(self, task_id: str, decision: str, note: str = "") -> dict:
        """Record a human decision in the ledger.

        The worker cannot receive a decision for a background job (see
        evidence/permissions/T09-permission-denied.json), so approval is modelled
        as "stop this attempt, record the decision, run a new attempt later".
        """
        self.store.assert_writable("request_approval")
        rec = self.store.get(task_id) or {}
        self.store.record_approval(task_id, decision, note,
                                   attempt_id=rec.get("current_attempt_id"))
        delivered = False
        reason = None
        try:
            self.adapter.request_approval(rec.get("worker_job_id") or task_id, decision, note)
            delivered = True
        except UnsupportedOperation as exc:
            reason = str(exc)
        self.store.append_event(task_id, "approval_recorded",
                                {"decision": decision, "delivered_to_worker": delivered})
        return {"recorded": True, "delivered_to_worker": delivered, "reason": reason,
                "next_step": ("stop the current attempt, then dispatch a new attempt with the "
                              "approved scope") if not delivered else "decision delivered"}
