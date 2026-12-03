"""Deterministic per-turn project attribution and write-project gating."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ld.chat_intent import ChatIntent, ChatIntentKind, ChatPolicyError

from .constants import (
    CONVERSATION_WINDOW,
    _PORTFOLIO_WRITE_MARKERS,
    ProjectRouting,
    _has_project_reference,
    _is_portfolio_answer,
)
from .heuristic_router import HeuristicIntentRouter


class _ProjectRoutingMixin:
    # ------------------------------------------------------------------ #
    # project routing
    # ------------------------------------------------------------------ #
    def _route_project(self, message: str, conversation_id: str,
                       explicit: str | None) -> ProjectRouting:
        """Decide which project *this turn* is about, and on what authority.

        All *deterministic* clues found in the sentence are gathered first and
        then reconciled — never "whichever check ran first wins":

        1. the project the caller selected for this turn;
        2. owner projects of task/goal ids present in the sentence (the ledger
           owns the project of its own rows);
        3. registered projects named by id or name in the sentence.

        If those clues point at more than one project the turn is ``ambiguous``:
        there is no ordering among them, because a sentence that names project B
        and task A does not mean "B, because a name was seen first" nor "A,
        because a task id was seen first".  Asking is the only honest answer.

        A demonstrative ("这个项目") is resolved afterwards from what this
        conversation actually discussed; ``none`` otherwise.  The first project in
        the registry, the most recently updated project and the operator's last
        click are all *absent* on purpose: none of them is a statement about what
        the human meant.
        """
        projects = self._safe("list_projects", self._tools.list_projects, [])
        selected = self._resolve_project(explicit) if explicit else None
        task_projects = self._projects_for_tasks(message)
        goal_projects = self._projects_for_goals(message)
        named = self._match_projects(message, projects)

        clues: list[str] = []

        def add(project_id: str | None) -> None:
            if project_id and project_id not in clues:
                clues.append(project_id)

        for project_id in ([selected] if selected else []):
            add(project_id)
        for project_id in task_projects + goal_projects + named:
            add(project_id)

        if len(clues) > 1:
            return ProjectRouting(None, "ambiguous", tuple(sorted(clues)))
        if len(clues) == 1:
            project_id = clues[0]
            if selected and project_id == selected:
                source = "selected"
            elif task_projects:
                source = "task"
            elif goal_projects:
                source = "goal"
            else:
                source = "named"
            return ProjectRouting(project_id, source)

        if _has_project_reference(message):
            return self._reference_project(conversation_id)

        # Nothing identified a project.  That is an honest "no project", never a
        # fallback to the first/most recent one.
        return ProjectRouting(None, "none")

    def _reference_project(self, conversation_id: str) -> ProjectRouting:
        """Resolve "这个项目" / "继续刚才的任务" from the conversation's own topic.

        The *most recent turn that has a routing record* decides, including a
        turn that was itself ambiguous: once the human asked about "A and B",
        "这个项目" has no referent, and quietly falling back to an older turn
        that mentioned only A would answer a question the human did not ask.
        Only a record-less turn (a confirmation, a system notice) is skipped,
        because those do not move the topic.

        This is topic tracking inside the transcript, which is what the
        demonstrative refers to; it is explicitly *not* "the project the ledger
        touched last" or "the project that is first in the registry".
        """
        for row in reversed(self._chats.recent_turns(
                conversation_id, limit=CONVERSATION_WINDOW * 2)):
            record = self._routing_of_turn(row)
            if record is None:
                continue
            project_id = record.get("project_id")
            if project_id:
                return ProjectRouting(str(project_id), "reference")
            candidates = tuple(sorted(str(item) for item in
                                      record.get("candidates") or ()))
            return ProjectRouting(None, "ambiguous", candidates)
        return ProjectRouting(None, "ambiguous", ())

    def _routing_of_turn(self, row: Mapping[str, Any]) -> dict[str, Any] | None:
        """The routing decision recorded for one stored turn, if any.

        New transcripts store it in the LD row's ``facts``.  Older ones only kept
        the ids, so they are read as "that one project" when there is exactly one
        — the same answer the old code gave, without pretending it saw a record.
        """
        facts = row.get("facts") or {}
        record = facts.get("project_routing")
        if isinstance(record, dict) and record.get("source"):
            return record
        intent = row.get("intent") or {}
        legacy = {str(item) for item in
                  (intent.get("project_id"), facts.get("project_id")) if item}
        if len(legacy) == 1:
            return {"source": "legacy", "project_id": legacy.pop()}
        if len(legacy) > 1:
            return {"source": "legacy", "candidates": sorted(legacy)}
        return None

    @staticmethod
    def _match_projects(message: str, projects: list[dict]) -> list[str]:
        """Every registered project whose id or name appears in the sentence.

        All matches are returned (not the first one) so that "alpha 和 beta 哪个
        更急?" is reported as ambiguous instead of silently picking one.
        """
        lowered = (message or "").lower()
        if not lowered:
            return []
        found: list[str] = []
        for project in projects:
            project_id = project.get("project_id")
            if not project_id or project_id in found:
                continue
            candidates = [str(project_id).lower()]
            name = project.get("name")
            if name and len(str(name).strip()) >= 2:
                candidates.append(str(name).strip().lower())
            if any(candidate and candidate in lowered for candidate in candidates):
                found.append(project_id)
        return found

    def _foreign_project_in(self, message: str, bound: str) -> str | None:
        """Another registered project explicitly named in the sentence.

        Used only to refuse a turn in a bound conversation.  It must not fire on
        the bound project itself (that is the normal case) nor on a bare task id.
        """
        projects = self._safe("list_projects", self._tools.list_projects, [])
        named = [item for item in self._match_projects(message, projects)
                 if item != bound]
        if len(named) == 1:
            return named[0]
        if len(named) > 1:
            return named[0]
        owner = self._project_for_task(message) or self._project_for_goal(message)
        if owner and owner != bound:
            return owner
        return None

    def _projects_for_tasks(self, message: str) -> list[str]:
        """Every project owning a task id that appears in the sentence.

        Plural on purpose: two task ids from two projects is not "the first task
        wins", it is a sentence whose target cannot be determined.
        """
        text = message or ""
        found: list[str] = []
        for task in self._safe("recent_tasks_all", self._all_task_rows, []):
            task_id = task.get("task_id")
            if task_id and task_id in text and task.get("project_id"):
                project_id = str(task["project_id"])
                if project_id not in found:
                    found.append(project_id)
        return found

    def _projects_for_goals(self, message: str) -> list[str]:
        """Every project owning a goal id that appears in the sentence."""
        text = message or ""
        found: list[str] = []
        for goal in self._safe("all_goals", self._goals.all_goals, []):
            goal_id = goal.get("goal_id")
            if goal_id and goal_id in text and goal.get("project_id"):
                project_id = str(goal["project_id"])
                if project_id not in found:
                    found.append(project_id)
        return found

    def _project_for_task(self, message: str) -> str | None:
        """Owner project of the task ids in the sentence, if they agree."""
        found = self._projects_for_tasks(message)
        return found[0] if len(found) == 1 else None

    def _project_for_goal(self, message: str) -> str | None:
        """Owner project of the goal ids in the sentence, if they agree."""
        found = self._projects_for_goals(message)
        return found[0] if len(found) == 1 else None

    def _all_task_rows(self) -> list[dict]:
        return list(self._tools.service.store.all())

    def _is_global(self, conversation_id: str) -> bool:
        """True when this conversation is not bound to a single project."""
        conversation = self._chats.get_conversation(conversation_id) or {}
        return not conversation.get("project_id")

    def _write_project(self, intent: ChatIntent, routing: ProjectRouting,
                       message: str) -> tuple[str | None, str | None]:
        """Resolve the project of a *write*, or explain why we will not.

        Returns ``(project_id, question)``.  ``question`` non-empty means the
        turn must be answered as a clarification: no Goal, no WorkItem, no
        resume, and no "nearest" project chosen on the human's behalf.

        The deterministic routing decision is the *only* authority here.  A
        project id carried by the intent is a **model output**: it can only ever
        agree with a decision that already resolved one, never create one.  If
        the router said ``none`` or ``ambiguous``, the model naming a valid
        registered project does not make the sentence about that project — it
        just means the model guessed, and a guess is exactly what must not start
        work.
        """
        candidates = ", ".join(routing.candidates) or ", ".join(
            sorted(str(item.get("project_id"))
                   for item in self._safe("list_projects",
                                          self._tools.list_projects, [])))
        if routing.source == "ambiguous":
            return None, (
                "这可能是多个项目中的一个："
                f"{', '.join(routing.candidates)}。写操作需要确定唯一项目，"
                "我没有创建任何目标。请指明项目名称或 ID（例如"
                "「推进 <项目ID>：<目标>」）。")
        if routing.project_id:
            resolved = self._require_project(routing.project_id)
            if intent.project_id and self._resolve_project(
                    intent.project_id) != resolved:
                # The model wants a different project than the one the sentence
                # deterministically points at.  Model output cannot move the
                # target of a write; refuse rather than pick a winner.
                return None, (
                    f"这一轮的项目归属已由确定性路由确定为 {resolved}，"
                    "与模型给出的项目不一致，因此我没有创建任何目标。"
                    f"如果确实要在 {intent.project_id} 上工作，请直接说明该项目。")
            return resolved, None
        if _has_project_reference(message):
            return None, (
                "对话里还没有可以指向的项目（或指向了不止一个），所以我没有"
                "创建任何目标。请明确项目名称或 ID。")
        # ``none``: the sentence resolved nothing.  ``intent.project_id`` is
        # deliberately ignored — see the docstring.
        if intent.project_id:
            return None, (
                "这一轮没有从你的话里确定目标项目（模型提到的 "
                f"{intent.project_id} 不能作为项目归属依据），因此我没有创建"
                f"任何目标。已注册项目：{candidates}。请明确说明项目名称或 ID。")
        return None, (
            "这次请求没有指明项目，写操作需要确定的项目归属，因此我没有创建"
            f"任何目标。已注册项目：{candidates}。请说明是哪一个。")

    # ------------------------------------------------------------------ #
    # classification
    # ------------------------------------------------------------------ #
    @staticmethod
    def _is_deterministic_portfolio_read(message: str,
                                         routing: ProjectRouting) -> bool:
        """Whether this turn is an unambiguous, cross-project *read*.

        This is a pre-route for one narrow class of question, **not** a fallback
        that repairs bad model output.  It deliberately requires all of:

        * no single project resolved for the turn — ``routing`` keeps its full
          authority, so a named/bound/selected project is never widened into a
          global report;
        * an unambiguous aggregation read per :class:`HeuristicIntentRouter`;
        * no imperative submission, and no write/confirmation vocabulary, so a
          mixed "summarise everything, then also create X" sentence cannot use a
          read-only shortcut to skip authorization or confirmation.

        Anything else keeps the existing model + strict validation path.
        """
        if routing.project_id is not None:
            return False
        if not HeuristicIntentRouter.is_portfolio_request(message):
            return False
        if HeuristicIntentRouter.is_imperative_submission(message):
            return False
        lowered = (message or "").lower()
        return not any(word in lowered for word in _PORTFOLIO_WRITE_MARKERS)
