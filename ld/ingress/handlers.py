"""Single-project read intent handlers and resolution utilities."""
from __future__ import annotations

from typing import Any

from ld.chat_intent import ChatIntent, ChatPolicyError

from .constants import _tokens


class _ChatHandlersMixin:
    def _project_status(self, intent, conversation, message):
        project_id = intent.project_id
        progress = self._tools.get_project_progress(project_id)
        brief = self._tools.get_project_brief(project_id)
        goals = self._goal_rows(project_id, include_completed=True)
        counts = progress.get("counts") or {}
        lines = [f"Project {progress.get('name')} ({project_id})", ""]
        lines.append(
            f"Tasks: {counts.get('total', 0)} total, {counts.get('active', 0)} active, "
            f"{counts.get('verified', 0)} verified, {counts.get('rejected', 0)} rejected, "
            f"{counts.get('inconclusive', 0)} inconclusive, "
            f"{counts.get('needs_approval', 0)} awaiting approval.")
        if goals:
            lines.append("")
            lines.append("Goals:")
            for goal in goals:
                lines.append(f"- {goal['goal_id']} [{goal['status']}]: "
                             f"{goal['goal_text'][:160]} "
                             f"({goal['task_count']} tasks, "
                             f"{goal['verified_tasks']} verified)")
        blocked = self._attention_items(progress)
        if blocked:
            lines.append("")
            lines.append("Needs attention:")
            for task in blocked:
                flags = ", ".join(task.get("attention_flags") or ["unknown"])
                lines.append(f"- {task['task_id']} ({task.get('state')}, "
                             f"{task.get('verdict')}): {flags}")
                if str(task.get("verdict")) in ("rejected", "inconclusive"):
                    lines.append("  the control plane rejected this task's declared "
                                 "assertions; review the failed assertion before "
                                 "resubmitting")
        recent = progress.get("recent_tasks") or []
        if recent:
            lines.append("")
            lines.append("Most recent tasks:")
            for task in recent[:5]:
                lines.append(f"- {task['task_id']} {task.get('state')}"
                             f"/{task.get('verdict')}: {task.get('title') or ''}"
                             .rstrip(": "))
        narrative = progress.get("narrative_progress") or []
        if narrative:
            lines.append("")
            lines.append("Narrative progress (candidate knowledge, not a verdict):")
            for entry in narrative[:5]:
                lines.append(f"- {entry['title']} [{entry.get('verification')}]")
        return "\n".join(lines), {
            "project_id": project_id, "counts": counts,
            "blocked": blocked, "goals": goals,
            "context_version": progress.get("context_version"),
            "entry_count": brief.get("entry_count"),
            "verified_context": brief.get("verified_count"),
        }, [goal["goal_id"] for goal in goals], None

    def _explain_blockers(self, intent, conversation, message):
        project_id = intent.project_id
        progress = self._tools.get_project_progress(project_id)
        blocked = self._attention_items(progress)
        goals = self._goal_rows(project_id)
        lines = [f"Blocking items in {progress.get('name')} ({project_id}):", ""]
        if not blocked:
            lines.append("- Nothing is waiting for a human decision right now.")
        for task in blocked:
            status = self._safe("get_task_status",
                                lambda tid=task["task_id"]:
                                self._tools.get_task_status(tid), {})
            lines.append(f"- {task['task_id']}: state={task.get('state')}, "
                         f"verdict={task.get('verdict')}, "
                         f"flags={', '.join(task.get('attention_flags') or []) or 'none'}")
            for warning in status.get("warnings") or []:
                lines.append(f"  warning: {str(warning)[:200]}")
            results = status.get("assertion_results") or []
            for result in results:
                if not result.get("passed", True):
                    lines.append(f"  failed assertion: {result.get('kind')} "
                                 f"{result.get('target')}")
        parked = [goal for goal in goals if goal["status"] == "needs_human"]
        if parked:
            lines.append("")
            lines.append("Goals stopped for a human:")
            for goal in parked:
                lines.append(f"- {goal['goal_id']}: {goal['goal_text'][:160]}")
                if goal.get("stop_reason"):
                    lines.append(f"  reason: {goal['stop_reason'][:300]}")
                lines.append("  Say 'confirm' after I stage a resume, or resume it "
                             "explicitly with `ld run-goal ... --resume`.")
        return "\n".join(lines), {
            "project_id": project_id, "blocked": blocked,
            "needs_human_goals": parked}, [g["goal_id"] for g in parked], None

    def _goal_status(self, intent, conversation, message):
        project_id = intent.project_id
        goals = self._goal_rows(
            project_id,
            include_completed=bool(intent.parameters.get("include_completed", True)))
        if not goals:
            return (f"Project {project_id} has no goals yet."), \
                {"project_id": project_id, "goals": []}, [], None
        lines = [f"Goals of project {project_id}:", ""]
        for goal in goals:
            lines.append(
                f"- {goal['goal_id']} [{goal['status']}]: {goal['goal_text'][:200]}")
            # Lifetime budgets are stamped on the first advancement, so an
            # unstarted goal honestly has no cap yet — never print "None" as if
            # the goal had zero budget left.
            max_tasks = goal["max_tasks"] if goal["max_tasks"] is not None \
                else "not yet stamped"
            max_decisions = (goal["max_decisions"]
                             if goal["max_decisions"] is not None
                             else "not yet stamped")
            lines.append(
                f"  tasks {goal['task_count']}/{max_tasks}, decisions "
                f"{goal['model_decision_count']}/{max_decisions}, "
                f"verified {goal['verified_tasks']}, current task "
                f"{goal.get('current_task_id') or 'none'}")
            if goal.get("last_action"):
                lines.append(f"  last step: {goal['last_action']} "
                             f"({goal.get('last_next_state')})")
            if goal.get("stop_reason"):
                lines.append(f"  stop reason: {goal['stop_reason'][:300]}")
        return "\n".join(lines), {"project_id": project_id, "goals": goals}, \
            [goal["goal_id"] for goal in goals], None

    def _task_status(self, intent, conversation, message):
        status = self._tools.get_task_status(intent.task_id)
        if intent.project_id and status.get("project_id") != intent.project_id:
            raise ChatPolicyError(
                f"task {intent.task_id} does not belong to project {intent.project_id}")
        lines = [f"Task {status['task_id']} ({status.get('project_id')})", ""]
        lines.append(f"Worker state: {status.get('state')}; "
                     f"control-plane verdict: {status.get('verdict')}; "
                     f"queue: {status.get('queue_status')}")
        if status.get("title"):
            lines.append(f"Title: {status['title']}")
        if status.get("attention_flags"):
            lines.append("Attention: " + ", ".join(status["attention_flags"]))
        results = status.get("assertion_results") or []
        if results:
            lines.append("")
            lines.append("Acceptance assertions:")
            for result in results:
                mark = "pass" if result.get("passed") else "FAIL"
                lines.append(f"- [{mark}] {result.get('kind')} {result.get('target')}"
                             + (f" = {result.get('value')}" if result.get("value") else ""))
        elif status.get("assertions"):
            lines.append("")
            lines.append("No assertion results recorded yet; the verdict cannot be "
                         "treated as a pass on Worker state alone.")
        if status.get("verdict") == "verified":
            lines.append("")
            lines.append("This verdict is the control plane's independent acceptance "
                         "of the declared assertions, not a guarantee of general "
                         "code quality.")
        elif status.get("verdict") in ("rejected", "inconclusive"):
            lines.append("")
            lines.append(f"The verdict {status['verdict']!r} was produced by the "
                         "control plane from the declared assertions; the Worker's "
                         "own final state is not a success claim. A resubmission "
                         "needs the underlying failure fixed, not a retry.")
        recall = self._safe(
            "get_recall_summary",
            lambda: self._tools.get_recall_summary(
                status.get("project_id"), object_type="task",
                object_id=status["task_id"], limit=50, char_budget=1_500),
            None)
        recall_refs = ((recall or {}).get("object") or {}).get("refs") or []
        attempts = [ref for ref in recall_refs
                    if ref.get("object_type") == "attempt"]
        sessions = [ref for ref in recall_refs
                    if ref.get("object_type") == "session"]
        evidence = [ref for ref in recall_refs
                    if ref.get("object_type") == "evidence"]
        if recall is not None:
            lines.append("")
            lines.append(
                f"Recall links: {len(attempts)} attempt(s), "
                f"{len(sessions)} session reference(s), "
                f"{len(evidence)} Ledger evidence row(s). Use their ids for "
                "an on-demand detail read; long history is not injected here.")
        return "\n".join(lines), {
            "task": status,
            "recall_refs": recall_refs,
            "recall_schema_version": (recall or {}).get("schema_version"),
        }, [], None

    def _knowledge_query(self, intent, conversation, message):
        project_id = intent.project_id
        entries = self._tools.service.context.list_entries(
            project_id, kind=intent.parameters.get("kind"))
        tags = {tag.lower() for tag in intent.parameters.get("tags") or []}
        keywords = _tokens(intent.parameters.get("keywords") or "")
        scored = []
        for entry in entries:
            entry_tags = {tag.lower() for tag in entry.get("tags") or []}
            overlap = _tokens(f"{entry['title']} {entry['body']}") & keywords
            score = 3.0 * len(entry_tags & tags) + 0.5 * min(len(overlap), 8)
            if entry.get("verification") == "verified":
                score += 1.0
            scored.append((score, entry))
        scored.sort(key=lambda item: (-item[0], item[1]["title"]))
        limit = int(intent.parameters.get("limit") or 5)
        chosen = [entry for _score, entry in scored[:limit]]
        if not chosen:
            return (f"No project knowledge in {project_id} matched that. "
                    "Say what you want to record and I will stage it as a "
                    "candidate entry for review."), \
                {"project_id": project_id, "entries": []}, [], None
        lines = [f"Project knowledge in {project_id} (most relevant first):", ""]
        for entry in chosen:
            lines.append(f"- [{entry['kind']}/{entry['verification']}] "
                         f"{entry['title']} (v{entry['version']}, id {entry['id']})")
            body = (entry.get("body") or "").strip().replace("\n", " ")
            lines.append(f"  {body[:400]}")
            if entry.get("evidence_refs"):
                lines.append("  evidence: " + ", ".join(entry["evidence_refs"][:5]))
            if entry.get("source"):
                lines.append(f"  source: {str(entry['source'])[:200]}")
        lines.append("")
        lines.append("Only entries marked 'verified' may be treated as a trusted "
                     "rule. Candidate knowledge is a proposal until evidence is "
                     "confirmed.")
        return "\n".join(lines), {
            "project_id": project_id,
            "context_version": self._tools.service.store.context_version(project_id),
            "entries": [{"id": e["id"], "kind": e["kind"], "title": e["title"],
                         "verification": e["verification"], "version": e["version"]}
                        for e in chosen]}, [], None

    def _clarify(self, intent, conversation, message):
        question = intent.parameters.get("question") or (
            "Which project should I look at?")
        return question, {"clarify": True}, [], None


    def _recent_task_ids(self, project_id: str | None) -> list[str]:
        if not project_id:
            return []
        try:
            return [task["task_id"] for task in
                    self._tools.get_project_tasks(project_id, limit=20)]
        except Exception:  # noqa: BLE001 - hint only
            return []

    def _project_label(self, project_id: str | None) -> str:
        """A human-readable project name for a confirmation, or the id itself.

        Only used in human-facing text, and only from the registry projection
        that already passed the security filter, so it never introduces a root
        path or local-domain content.
        """
        if not project_id:
            return "（未指定）"
        for item in self._safe("list_projects", self._tools.list_projects, []):
            if item.get("project_id") == project_id:
                name = item.get("name")
                if name and "local" in self._domains:
                    return str(name)
                break
        return project_id

    def _resolve_project(self, requested: str | None) -> str | None:
        if requested is None:
            return None
        projects = self._tools.list_projects()
        for item in projects:
            if requested in (item.get("project_id"), item.get("name")):
                return item["project_id"]
        raise KeyError(f"no project {requested}")

    def _require_project(self, requested: str | None) -> str:
        """Resolve a project for a *write* intent, or refuse the turn.

        A chat sentence is not allowed to invent a project: ``ChatIntent`` only
        checks that ``project_id`` is non-empty, so every write path resolves it
        against the registry here and fails closed with a policy error (never a
        ``KeyError``, and never an implicit "create it for me").
        """
        if not requested:
            raise ChatPolicyError(
                "this request needs a registered project; name one explicitly")
        projects = self._tools.list_projects()
        for item in projects:
            if requested in (item.get("project_id"), item.get("name")):
                return item["project_id"]
        known = ", ".join(sorted(str(item.get("project_id")) for item in projects)) \
            or "none"
        raise ChatPolicyError(
            f"no project {requested}; registered projects: {known}")

    @staticmethod
    def _safe(label: str, operation, default):
        """Best-effort read used only for classifier hints."""
        try:
            return operation()
        except Exception:  # noqa: BLE001 - a hint must never break the turn
            return default
