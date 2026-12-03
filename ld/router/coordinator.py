"""Global LD Coordinator composed from guards, actions, and goal engine."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ld.decision import (
    DecisionPolicyError,
    DecisionValidationError,
    LDAction,
    LDDecision,
)
from ld.tools import LDTools

from .actions import _CoordinatorActionsMixin
from .goal_engine import _GoalEngineMixin
from .guards import _CoordinatorGuardsMixin
from .models import _SECURITY_DOMAINS, DecisionModel


class LDCoordinator(
    _CoordinatorGuardsMixin,
    _CoordinatorActionsMixin,
    _GoalEngineMixin,
):
    """Execute one globally coordinated LD decision."""

    def __init__(
        self,
        tools: LDTools,
        model: DecisionModel | Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        *,
        model_authorized_security_domains: tuple[str, ...] = (),
        goal_security_domain: str = "local",
        fault_hook: Callable[[str], None] | None = None,
    ):
        unknown = set(model_authorized_security_domains) - _SECURITY_DOMAINS
        if unknown:
            raise ValueError(
                "unknown model security domains: " + ", ".join(sorted(unknown)))
        if goal_security_domain not in _SECURITY_DOMAINS:
            raise ValueError(f"unknown goal security domain: {goal_security_domain}")
        self._tools = tools
        self._model = model
        self._model_domains = tuple(sorted(set(model_authorized_security_domains)))
        self._goal_security_domain = goal_security_domain
        # Test-only crash injection at named persistence boundaries; None in
        # production.  See scripts/t39_m4_goal_reliability.py.
        self._fault_hook = fault_hook

    def _hook(self, point: str) -> None:
        if self._fault_hook is not None:
            self._fault_hook(point)

    def run_once(
        self,
        goal: str,
        project_id: str | None = None,
        dry_run: bool = False,
        *,
        goal_context: Mapping[str, Any] | None = None,
        goal_ref: str | None = None,
        submit_executor: Callable[..., dict] | None = None,
        replay_decision: Mapping[str, Any] | None = None,
        retry_feedback: str | None = None,
    ) -> dict[str, Any]:
        """Plan and optionally execute exactly one LD action.

        ``goal_context`` / ``goal_ref`` / ``submit_executor`` /
        ``replay_decision`` are internal seams used by :meth:`run_goal`;
        external callers keep the single-turn semantics and never pass them.
        ``replay_decision`` re-executes an already persisted, validated
        decision through the same safety gates without calling the model.
        ``retry_feedback`` carries the *validator error* of a previous
        attempt into the model input ("previous_attempt_error"), so a retry
        can correct a structurally invalid decision instead of resampling
        blind.  It never bypasses validation: the corrected output goes
        through the same schema gates.
        """
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal must be a non-empty string")
        if not isinstance(dry_run, bool):
            raise ValueError("dry_run must be a boolean")

        normalized_goal = goal.strip()
        goal_ref = goal_ref or self._goal_ref(normalized_goal)
        projects = self._tools.list_projects()
        selected_id = self._resolve_project_id(projects, project_id)
        if replay_decision is None and self._model is None:
            return self._human_result(
                project_id=selected_id,
                reason="LD decision model is not configured; no decision was fabricated",
                next_state="model_not_configured",
                blocking_reasons=["model_not_configured"],
                evidence_refs=[],
                source="coordinator",
                dry_run=dry_run,
            )
        if (replay_decision is None
                and self._goal_security_domain not in self._model_domains):
            return self._human_result(
                project_id=selected_id,
                reason=(
                    f"model is not authorized for the goal security domain "
                    f"{self._goal_security_domain!r}; model was not called"
                ),
                next_state="human_required",
                blocking_reasons=[
                    f"security_domain_unauthorized:{self._goal_security_domain}"
                ],
                evidence_refs=[],
                source="security_guard",
                dry_run=dry_run,
            )
        brief = None
        full_progress = None
        model_progress = None
        if selected_id:
            brief = self._tools.get_project_brief(
                selected_id, allowed_security_domains=self._model_domains)
            full_progress = self._tools.get_project_progress(selected_id)
            model_progress = self._tools.get_project_progress(
                selected_id, allowed_security_domains=self._model_domains)

        model_call_error: Exception | None = None
        model_output_error: Exception | None = None
        decision = None
        try:
            if replay_decision is not None:
                raw = replay_decision
            else:
                model_input = self._decision_input(
                    normalized_goal, projects, selected_id, brief, model_progress,
                    goal_context=goal_context, feedback=retry_feedback)
                try:
                    raw = (self._model.decide(model_input)
                           if hasattr(self._model, "decide") else self._model(model_input))
                except Exception as exc:  # noqa: BLE001 - transport boundary
                    # A *transport* failure (timeout, HTTP, malformed payload) is
                    # not a decision and not a policy event: it is retryable.
                    # Marking it separately lets the goal runner back off instead
                    # of parking the goal in needs_human on the first hiccup,
                    # while still never fabricating a decision.
                    model_call_error = exc
                    raw = None
            if model_call_error is None:
                if not isinstance(raw, Mapping):
                    raise DecisionValidationError(
                        "model output must be one structured object")
                # Schema/shape errors are a *generation* defect: the model tried
                # to answer but produced something incomplete (e.g. an assertion
                # without ``target``).  That is retryable, and it is materially
                # different from proposing a forbidden action or reaching outside
                # the authorized project — those are policy violations and must
                # stay permanently closed.  Keeping the two apart is what stops a
                # perfectly healthy goal from being parked forever because one
                # sample omitted a field, without ever loosening the policy gate.
                try:
                    decision = LDDecision.from_mapping(raw)
                except DecisionPolicyError:
                    # Forbidden action / invented field: fail closed, permanently.
                    raise
                except DecisionValidationError as exc:
                    model_output_error = exc
                    decision = None
                if decision is not None:
                    decision = self._resolve_decision_project(
                        decision, projects, selected_id)
                    self._validate_decision_scope(decision, selected_id)
        except Exception as exc:  # model/validation boundary must fail closed
            return self._human_result(
                project_id=selected_id,
                reason=f"model decision rejected: {type(exc).__name__}: {exc}",
                next_state="invalid_model_decision",
                blocking_reasons=["model_decision_invalid"],
                evidence_refs=[],
                source="decision_validator",
                dry_run=dry_run,
            )
        if model_call_error is not None:
            result = self._human_result(
                project_id=selected_id,
                reason=(f"model call failed: {type(model_call_error).__name__}: "
                        f"{model_call_error}"),
                next_state="model_call_failed",
                blocking_reasons=["model_call_failed"],
                evidence_refs=[],
                source="model_boundary",
                dry_run=dry_run,
            )
            result["model_call_failed"] = True
            return result
        if decision is None:
            result = self._human_result(
                project_id=selected_id,
                reason=(f"model output rejected: "
                        f"{type(model_output_error).__name__}: {model_output_error}"),
                next_state="model_output_invalid",
                blocking_reasons=["model_output_invalid"],
                evidence_refs=[],
                source="decision_validator",
                dry_run=dry_run,
            )
            # Same retry contract as a transport failure: no decision was made,
            # so the caller may retry the *same* step after a bounded backoff.
            result["model_call_failed"] = True
            result["model_output_invalid"] = True
            return result

        target_progress = full_progress
        target_brief = brief
        if decision.project_id and decision.project_id != selected_id:
            target_brief = self._tools.get_project_brief(decision.project_id)
            target_progress = self._tools.get_project_progress(decision.project_id)

        # Project-level attention flags do not prevent bounded reads.  They gate
        # new writes after the proposed action is known, so an LD can still
        # inspect the affected task and report useful evidence to the owner.
        if decision.action is LDAction.SUBMIT_TASK and target_progress:
            blockers = self._project_attention_blockers(target_progress)
            if blockers:
                return self._human_result(
                    project_id=decision.project_id,
                    reason="deterministic project safety gate requires Human Owner input",
                    next_state="human_required",
                    blocking_reasons=blockers,
                    evidence_refs=self._blocker_evidence(target_progress),
                    source="deterministic_guard",
                    dry_run=dry_run,
                    decision=decision,
                )

        merge_blockers = self._relevant_needs_merge(decision, target_progress)
        if merge_blockers:
            return self._human_result(
                project_id=decision.project_id,
                reason="needs_merge context affects the proposed task prerequisites",
                next_state="human_required",
                blocking_reasons=merge_blockers,
                evidence_refs=[
                    f"context:{entry['entry_id']}"
                    for entry in (target_progress or {}).get("needs_merge_context", [])
                ],
                source="deterministic_guard",
                dry_run=dry_run,
                decision=decision,
            )

        decision_location_problem = self._decision_execution_location_problem(
            decision, target_brief)
        if decision_location_problem:
            return self._human_result(
                project_id=decision.project_id,
                reason="proposed task execution location is not safely executable",
                next_state="human_required",
                blocking_reasons=[decision_location_problem],
                evidence_refs=list(decision.evidence_refs),
                source="deterministic_guard",
                dry_run=dry_run,
                decision=decision,
            )

        if dry_run:
            return {
                "action": decision.action.value,
                "project_id": decision.project_id,
                "reason": decision.reason,
                "evidence_refs": list(decision.evidence_refs),
                "task_id": decision.parameters.get("task_id"),
                "next_state": "planned",
                "executed": False,
                "dry_run": True,
                "decision_source": "model",
                "decision": decision.to_dict(),
            }

        try:
            return self._execute(decision, goal_ref=goal_ref,
                                 submit_executor=submit_executor)
        except Exception as exc:  # tool boundary fails closed; never invent success
            return self._human_result(
                project_id=decision.project_id,
                reason=f"LD action failed: {type(exc).__name__}: {exc}",
                next_state="human_required",
                blocking_reasons=["ld_action_failed"],
                evidence_refs=list(decision.evidence_refs),
                source="tool_boundary",
                dry_run=False,
                decision=decision,
            )
