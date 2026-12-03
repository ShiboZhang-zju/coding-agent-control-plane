"""Bounded model input construction and deterministic safety guards."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ld.decision import (
    DecisionValidationError,
    LDAction,
    LDDecision,
    decision_schema,
)

from .models import _HUMAN_ATTENTION_FLAGS


class _CoordinatorGuardsMixin:
    # ------------------------------------------------------------------ #
    # bounded model input
    # ------------------------------------------------------------------ #
    def _decision_input(
        self,
        goal: str,
        projects: list[dict],
        selected_id: str | None,
        brief: dict | None,
        progress: dict | None,
        goal_context: Mapping[str, Any] | None = None,
        feedback: str | None = None,
    ) -> dict[str, Any]:
        local_allowed = "local" in self._model_domains
        project_rows = []
        for item in projects:
            row = {
                "project_id": item["project_id"],
                "active": item.get("active"),
                "context_version": item.get("context_version"),
                "task_count": item.get("task_count"),
                "verified": item.get("verified"),
                "rejected": item.get("rejected"),
            }
            if local_allowed:
                row["name"] = item.get("name")
            project_rows.append(row)

        selected = None
        if brief and progress:
            selected = {
                "brief": {
                    key: brief.get(key)
                    for key in (
                        "project_id", "active", "context_version", "entry_count",
                        "verified_count", "background", "constraints", "progress",
                        "open_questions", "context_visibility", "tasks",
                    )
                },
                "workspaces": [
                    {key: workspace.get(key) for key in (
                        "id", "node_id", "is_default", "active", "executable")}
                    for workspace in brief.get("workspaces", [])
                ],
                "progress": {
                    "project_id": progress.get("project_id"),
                    "context_version": progress.get("context_version"),
                    "counts": progress.get("counts"),
                    "derived_from": progress.get("derived_from"),
                    "blocked_tasks": [
                        {key: task.get(key) for key in (
                            "task_id", "state", "verdict", "queue_status",
                            "attention_flags")}
                        for task in progress.get("blocked_tasks", [])
                    ],
                    "narrative_progress": progress.get("narrative_progress", []),
                    "needs_merge_context": progress.get("needs_merge_context", []),
                    "recent_tasks": [
                        self._model_task_row(task, local_allowed)
                        for task in progress.get("recent_tasks", [])
                    ],
                },
            }
        return {
            "schema_version": "m4-a.v1",
            "goal": goal,
            "requested_project_id": selected_id,
            "projects": project_rows,
            "selected_project": selected,
            **({"goal_state": dict(goal_context)} if goal_context else {}),
            **({"previous_attempt_error": feedback[:300]} if feedback else {}),
            "security": {
                "authorized_project_context_domains": list(self._model_domains),
                "goal_security_domain": self._goal_security_domain,
                "local_project_content_included": local_allowed,
                "note": (
                    "Project roots, Effective Prompts and unapproved security domains "
                    "are excluded from model input."
                ),
            },
            "rules": [
                "Return exactly one structured decision; never return Python or shell code.",
                "Do not approve, deny, modify constraints/verified knowledge, mutate an "
                "Effective Prompt, dispatch a Worker directly, or request Handoff.",
                "Use request_human for approval, uncertainty, unsafe execution location, "
                "or unresolved control-plane state.",
                "Use finish only with an explicit verified task associated with the "
                "current goal; project counts are auxiliary evidence only.",
            ] + ([
                "previous_attempt_error: your previous response was rejected by the "
                "control plane's decision validator. Read the error, fix the flagged "
                "fields, and return exactly one corrected decision that satisfies "
                "decision_schema.",
            ] if feedback else []),
            "decision_schema": decision_schema(),
        }

    @staticmethod
    def _model_task_row(task: dict, local_allowed: bool) -> dict:
        row = {key: task.get(key) for key in (
            "task_id", "state", "verdict", "queue_status", "context_version",
            "created_at",
        )}
        if local_allowed:
            row["title"] = task.get("title")
        return row

    # ------------------------------------------------------------------ #
    # deterministic guards
    # ------------------------------------------------------------------ #
    @staticmethod
    def _resolve_project_id(projects: list[dict], requested: str | None) -> str | None:
        if requested is None:
            return None
        if not isinstance(requested, str) or not requested.strip():
            raise ValueError("project_id must be a non-empty id or name")
        matches = [item for item in projects
                   if requested in (item.get("project_id"), item.get("name"))]
        if not matches:
            raise KeyError(f"no project {requested}")
        return matches[0]["project_id"]

    @staticmethod
    def _resolve_decision_project(
        decision: LDDecision,
        projects: list[dict],
        selected_id: str | None,
    ) -> LDDecision:
        if decision.project_id is None:
            if (selected_id and decision.action is LDAction.INSPECT
                    and decision.parameters.get("tool") in {
                        "get_task_status", "get_task_provenance",
                    }):
                return LDDecision(
                    action=decision.action,
                    project_id=selected_id,
                    reason=decision.reason,
                    evidence_refs=decision.evidence_refs,
                    parameters=decision.parameters,
                )
            return decision
        matches = [item for item in projects
                   if decision.project_id in (item.get("project_id"), item.get("name"))]
        if not matches:
            raise DecisionValidationError(f"unknown decision project {decision.project_id}")
        resolved = matches[0]["project_id"]
        if selected_id and resolved != selected_id:
            raise DecisionValidationError(
                f"decision project {resolved} does not match requested project {selected_id}")
        return LDDecision(
            action=decision.action,
            project_id=resolved,
            reason=decision.reason,
            evidence_refs=decision.evidence_refs,
            parameters=decision.parameters,
        )

    @staticmethod
    def _validate_decision_scope(decision: LDDecision, selected_id: str | None) -> None:
        if selected_id and decision.project_id not in (selected_id, None):
            raise DecisionValidationError("decision escaped the requested project scope")
        if (selected_id and decision.action not in (LDAction.INSPECT, LDAction.REQUEST_HUMAN)
                and decision.project_id is None):
            raise DecisionValidationError("project-scoped action requires project_id")
        if (decision.action is LDAction.INSPECT
                and decision.parameters.get("tool") in {
                    "get_task_status", "get_task_provenance",
                } and decision.project_id is None):
            raise DecisionValidationError(
                "task inspection requires an explicit project scope")

    @staticmethod
    def _project_attention_blockers(progress: dict) -> list[str]:
        blockers: list[str] = []
        for task in progress.get("blocked_tasks", []):
            for flag in task.get("attention_flags", []):
                if flag in _HUMAN_ATTENTION_FLAGS:
                    blockers.append(f"{flag}:task:{task.get('task_id')}")
        return list(dict.fromkeys(blockers))

    @staticmethod
    def _blocker_evidence(progress: dict) -> list[str]:
        return [f"task:{task['task_id']}" for task in progress.get("blocked_tasks", [])
                if task.get("task_id")]

    @staticmethod
    def _decision_execution_location_problem(
        decision: LDDecision,
        brief: dict | None,
    ) -> str | None:
        if decision.action is not LDAction.SUBMIT_TASK:
            return None
        if not brief:
            return "execution_location_ambiguous:no_project_brief"
        if not brief.get("active"):
            return "project_disabled"
        requested = decision.parameters.get("workspace_id")
        workspaces = brief.get("workspaces", [])
        if requested:
            matches = [workspace for workspace in workspaces
                       if workspace.get("id") == requested]
            if len(matches) != 1:
                return f"execution_location_unknown:{requested}"
            workspace = matches[0]
        else:
            defaults = [workspace for workspace in workspaces
                        if workspace.get("is_default")]
            if len(defaults) != 1:
                return "execution_location_ambiguous:no_single_default_workspace"
            workspace = defaults[0]
        if not workspace.get("active"):
            return f"execution_location_unavailable:{workspace.get('id')}:inactive"
        if workspace.get("node_id") != "local" or not workspace.get("executable"):
            return f"execution_location_unsupported:{workspace.get('id')}:remote"
        return None

    @staticmethod
    def _relevant_needs_merge(
        decision: LDDecision,
        progress: dict | None,
    ) -> list[str]:
        if decision.action is not LDAction.SUBMIT_TASK or not progress:
            return []
        prerequisites = set(decision.parameters.get("prerequisites") or [])
        require_constraints = bool(
            decision.parameters.get("require_verified_constraints"))
        blockers: list[str] = []
        for entry in progress.get("needs_merge_context", []):
            entry_tags = set(entry.get("tags") or [])
            relevant = bool(prerequisites & entry_tags)
            relevant = relevant or entry.get("entry_id") in prerequisites
            relevant = relevant or entry.get("title") in prerequisites
            relevant = relevant or (
                require_constraints and entry.get("kind") == "constraints")
            if relevant:
                blockers.append(f"needs_merge:context:{entry.get('entry_id')}")
        return blockers
