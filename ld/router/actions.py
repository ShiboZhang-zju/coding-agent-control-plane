"""Single-turn LD action execution, inspection, and finish validation."""
from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from typing import Any

from ld.decision import DecisionValidationError, LDAction, LDDecision

from .models import _HUMAN_ATTENTION_FLAGS


class _CoordinatorActionsMixin:
    # ------------------------------------------------------------------ #
    # execution
    # ------------------------------------------------------------------ #
    def _execute(self, decision: LDDecision, *, goal_ref: str,
                 submit_executor: Callable[..., dict] | None = None) -> dict[str, Any]:
        if decision.action is LDAction.INSPECT:
            result = self._inspect(decision)
            return self._result(
                decision,
                result=result,
                task_id=decision.parameters.get("task_id"),
                next_state="inspection_complete",
            )
        if decision.action is LDAction.SUBMIT_TASK:
            if submit_executor is not None:
                result = submit_executor(decision, goal_ref)
            else:
                result = self._tools.submit_project_task(
                    decision.project_id or "", **decision.parameters, goal_ref=goal_ref)
            flags = set(result.get("attention_flags") or [])
            if result.get("queue_status") == "needs_approval":
                flags.add("needs_approval")
            next_state = "human_required" if flags else "task_submitted"
            return self._result(
                decision,
                result=result,
                task_id=result.get("task_id"),
                next_state=next_state,
                blocking_reasons=sorted(flags),
            )
        if decision.action is LDAction.WAIT:
            status = self._tools.get_task_status(decision.parameters["task_id"])
            self._require_task_project(status, decision.project_id)
            flags = set(status.get("attention_flags") or []) & _HUMAN_ATTENTION_FLAGS
            if flags:
                next_state = "human_required"
            elif status.get("verdict") == "verified":
                next_state = "task_verified"
            elif status.get("verdict") in ("rejected", "inconclusive"):
                next_state = "human_required"
            else:
                next_state = "waiting"
            return self._result(
                decision,
                result=status,
                task_id=status.get("task_id"),
                next_state=next_state,
                blocking_reasons=sorted(flags),
            )
        if decision.action is LDAction.REQUEST_HUMAN:
            return self._result(
                decision,
                result={"question": decision.parameters["question"]},
                next_state="human_required",
                blocking_reasons=decision.parameters.get("blocking_reasons") or [],
            )
        return self._finish(decision, goal_ref=goal_ref)

    def _inspect(self, decision: LDDecision) -> Any:
        tool = decision.parameters["tool"]
        if tool == "list_projects":
            return self._tools.list_projects()
        if tool == "get_project_brief":
            return self._tools.get_project_brief(decision.project_id or "")
        if tool == "get_project_progress":
            return self._tools.get_project_progress(decision.project_id or "")
        if tool == "get_project_tasks":
            return self._tools.get_project_tasks(
                decision.project_id or "", limit=decision.parameters.get("limit", 200))
        if tool == "get_recall_summary":
            return self._tools.get_recall_summary(
                decision.project_id or "",
                object_type=decision.parameters.get("object_type", "project"),
                object_id=decision.parameters.get("object_id"),
                limit=decision.parameters.get("limit", 20),
                char_budget=decision.parameters.get("char_budget", 3_000),
                cursor=decision.parameters.get("cursor"),
                max_total_nodes=decision.parameters.get(
                    "max_total_nodes", 1_000),
                max_depth=decision.parameters.get("max_depth", 8),
                max_output_bytes=decision.parameters.get(
                    "max_output_bytes", 65_536),
                # The model cannot grant itself a security domain.  The
                # coordinator supplies the operator-configured allow-list.
                allowed_security_domains=self._model_domains,
            )
        if tool == "get_recall_detail":
            return self._tools.get_recall_detail(
                decision.project_id or "",
                decision.parameters["object_type"],
                decision.parameters["object_id"],
                limit=decision.parameters.get("limit", 50),
                char_budget=decision.parameters.get("char_budget", 8_000),
                cursor=decision.parameters.get("cursor"),
                max_total_nodes=decision.parameters.get(
                    "max_total_nodes", 1_000),
                max_depth=decision.parameters.get("max_depth", 8),
                max_output_bytes=decision.parameters.get(
                    "max_output_bytes", 65_536),
                allowed_security_domains=self._model_domains,
            )
        if tool == "get_task_status":
            result = self._tools.get_task_status(decision.parameters["task_id"])
        else:
            # Provenance contains the frozen Effective Prompt.  Check the
            # low-sensitivity status projection first, then retrieve the
            # model-filtered view (M4B-01): prompts and unauthorized context
            # never enter model-visible results.
            status = self._tools.get_task_status(decision.parameters["task_id"])
            self._require_task_project(status, decision.project_id)
            result = self._tools.get_task_provenance(
                decision.parameters["task_id"],
                allowed_security_domains=self._model_domains)
        self._require_task_project(result, decision.project_id)
        return result

    def _finish(self, decision: LDDecision, *, goal_ref: str) -> dict[str, Any]:
        checked: list[dict[str, Any]] = []
        goal_linked_tasks: list[str] = []
        task_ids = list(decision.parameters.get("verified_task_ids") or [])
        task_ids.extend(
            condition["task_id"]
            for condition in decision.parameters.get("completion_conditions", [])
            if condition["kind"] == "task_verdict")
        for task_id in dict.fromkeys(task_ids):
            status = self._tools.get_task_status(task_id)
            self._require_task_project(status, decision.project_id)
            if status.get("verdict") != "verified":
                return self._human_result(
                    project_id=decision.project_id,
                    reason=f"finish evidence task {task_id} is not verified",
                    next_state="human_required",
                    blocking_reasons=[f"unverified_finish_evidence:task:{task_id}"],
                    evidence_refs=list(decision.evidence_refs),
                    source="finish_validator",
                    dry_run=False,
                    decision=decision,
                )
            if not self._references_task(decision.evidence_refs, task_id):
                return self._human_result(
                    project_id=decision.project_id,
                    reason=f"finish evidence_refs do not identify verified task {task_id}",
                    next_state="human_required",
                    blocking_reasons=[f"missing_finish_reference:task:{task_id}"],
                    evidence_refs=list(decision.evidence_refs),
                    source="finish_validator",
                    dry_run=False,
                    decision=decision,
                )
            if status.get("ld_goal_ref") == goal_ref:
                goal_linked_tasks.append(task_id)
            checked.append({"kind": "task_verdict", "task_id": task_id,
                            "actual": "verified", "passed": True,
                            "current_goal": status.get("ld_goal_ref") == goal_ref})

        if not goal_linked_tasks:
            return self._human_result(
                project_id=decision.project_id,
                reason=("finish evidence has no verified WorkItem associated with "
                        "the current Human Owner goal"),
                next_state="human_required",
                blocking_reasons=["finish_evidence_not_linked_to_current_goal"],
                evidence_refs=list(decision.evidence_refs),
                source="finish_validator",
                dry_run=False,
                decision=decision,
            )

        project_conditions = [
            condition for condition in decision.parameters.get("completion_conditions", [])
            if condition["kind"] == "project_count"
        ]
        if project_conditions:
            progress = self._tools.get_project_progress(decision.project_id or "")
            if not self._references_project_progress(
                    decision.evidence_refs, decision.project_id or ""):
                return self._human_result(
                    project_id=decision.project_id,
                    reason="finish evidence_refs do not identify the project progress projection",
                    next_state="human_required",
                    blocking_reasons=["missing_finish_reference:project_progress"],
                    evidence_refs=list(decision.evidence_refs),
                    source="finish_validator",
                    dry_run=False,
                    decision=decision,
                )
            for condition in project_conditions:
                actual = int(progress["counts"].get(condition["field"], 0))
                expected = condition["value"]
                passed = {
                    "eq": actual == expected,
                    "gte": actual >= expected,
                    "lte": actual <= expected,
                }[condition["operator"]]
                checked.append({**condition, "actual": actual, "passed": passed})
                if not passed:
                    return self._human_result(
                        project_id=decision.project_id,
                        reason="a deterministic finish condition is not satisfied",
                        next_state="human_required",
                        blocking_reasons=[
                            f"finish_condition_failed:{condition['field']}:"
                            f"{condition['operator']}:{expected}:actual:{actual}"
                        ],
                        evidence_refs=list(decision.evidence_refs),
                        source="finish_validator",
                        dry_run=False,
                        decision=decision,
                    )
        return self._result(
            decision,
            result={"verified_conditions": checked,
                    "current_goal_task_ids": goal_linked_tasks},
            next_state="finished",
        )

    @staticmethod
    def _goal_ref(goal: str) -> str:
        return "sha256:" + hashlib.sha256(goal.encode("utf-8")).hexdigest()

    @staticmethod
    def _require_task_project(task: Mapping[str, Any], project_id: str | None) -> None:
        if project_id and task.get("project_id") != project_id:
            raise DecisionValidationError(
                f"task {task.get('task_id')} belongs to project "
                f"{task.get('project_id')}, not {project_id}")

    @staticmethod
    def _references_task(refs: tuple[str, ...], task_id: str) -> bool:
        accepted = {task_id, f"task:{task_id}", f"ledger:task:{task_id}"}
        return bool(accepted & set(refs))

    @staticmethod
    def _references_project_progress(refs: tuple[str, ...], project_id: str) -> bool:
        accepted = {
            f"project:{project_id}:progress",
            f"ledger:project:{project_id}:progress",
        }
        return bool(accepted & set(refs))

    @staticmethod
    def _result(
        decision: LDDecision,
        *,
        result: Any = None,
        task_id: str | None = None,
        next_state: str,
        blocking_reasons: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "action": decision.action.value,
            "project_id": decision.project_id,
            "reason": decision.reason,
            "evidence_refs": list(decision.evidence_refs),
            "task_id": task_id,
            "next_state": next_state,
            "executed": True,
            "dry_run": False,
            "decision_source": "model",
            "decision": decision.to_dict(),
            "blocking_reasons": blocking_reasons or [],
            "result": result,
        }

    @staticmethod
    def _human_result(
        *,
        project_id: str | None,
        reason: str,
        next_state: str,
        blocking_reasons: list[str],
        evidence_refs: list[str],
        source: str,
        dry_run: bool,
        decision: LDDecision | None = None,
    ) -> dict[str, Any]:
        question = "Human Owner decision is required before LD can continue."
        return {
            "action": "request_human",
            "project_id": project_id,
            "reason": reason,
            "evidence_refs": evidence_refs,
            "task_id": None,
            "next_state": next_state,
            "executed": False,
            "dry_run": dry_run,
            "decision_source": source,
            "decision": decision.to_dict() if decision else None,
            "blocking_reasons": blocking_reasons,
            "result": {"question": question},
        }
