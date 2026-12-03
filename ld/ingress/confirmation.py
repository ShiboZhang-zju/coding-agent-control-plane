"""Goal submission staging, resume staging, and atomic confirmation flow."""
from __future__ import annotations

import json
import time
from typing import Any

from ld.chat_intent import (
    ChatIntent,
    ChatIntentKind,
    ChatPolicyError,
    ChatValidationError,
)
from ld.chat_store import normalize_confirmation
from ld.goal_store import GoalStoreError, goal_identity

from .constants import MAX_GOAL_CHARS, _intent_from_dict, _stop_signature
from .heuristic_router import HeuristicIntentRouter


class _ConfirmationMixin:
    # -- write handlers ------------------------------------------------- #
    def _submit_goal(self, intent, conversation, message, *,
                     staged: bool = False):
        project_id = self._require_project(intent.project_id)
        goal_text = intent.parameters["goal"].strip()
        if not goal_text:
            raise ChatValidationError("submit_goal needs a non-empty objective")
        if len(goal_text) > MAX_GOAL_CHARS:
            # The objective *is* the goal identity (``goal_identity`` hashes it),
            # so a truncated objective is a different goal.  Refuse instead of
            # silently shortening what will be executed.
            raise ChatValidationError(
                f"submit_goal objective is {len(goal_text)} characters; the limit "
                f"is {MAX_GOAL_CHARS}. Shorten it — a truncated objective would be "
                "a different goal than the one you confirm.")
        goal_id, goal_ref = goal_identity(goal_text, project_id)
        existing = self._goals.get(goal_id) or {}
        if staged:
            # A model proposed work that the deterministic router does not read
            # as an imperative.  Nothing is written yet: the owner confirms.
            # The FULL objective is stored (bounded by MAX_GOAL_CHARS): storing a
            # prefix made the confirmed goal_id differ from the staged one.
            pending = {"kind": "submit_goal", "goal_id": goal_id,
                       "goal_ref": goal_ref, "project_id": project_id,
                       "goal_text": goal_text, "staged_at": time.time(),
                       "origin": intent.reason[:200]}
            # Everything the human is agreeing to, spelled out — including the
            # *complete* objective (bounded by MAX_GOAL_CHARS, which is what a
            # goal may be).  A truncated preview would let someone confirm text
            # they have not read, and the goal id is a hash of the full text.
            answer = (f"我理解这是要在这个项目开始工作：\n"
                      f"  项目名称：{self._project_label(project_id)}\n"
                      f"  项目 ID：{project_id}\n"
                      f"  Goal 正文：{goal_text}\n"
                      f"  目标 ID：{goal_id}\n\n"
                      "如果这不是你的意思，回复 'cancel'。回复 'confirm' 才会创建；"
                      "目前还没有创建或派发任何东西，也不会在这里授予预算。")
            return answer, {"project_id": project_id, "goal_id": goal_id,
                            "goal_ref": goal_ref, "staged": True,
                            "goal_chars": len(goal_text),
                            "reused": bool(existing)}, [], pending

        goal = self._goals.get_or_create(goal_id, project_id, goal_text, goal_ref)
        status = goal.get("status")
        lines = []
        if existing:
            lines.append(f"Goal {goal_id} already exists for project {project_id} "
                         f"(status: {status}). I reused it instead of creating a "
                         "second one.")
        else:
            lines.append(f"Goal {goal_id} created for project {project_id}: "
                         f"{goal_text}")
        others = [item for item in self._goals.find_by_project(project_id)
                  if item.get("goal_id") != goal_id
                  and item.get("status") in ("active", "waiting", "needs_human")]
        if others:
            lines.append("")
            lines.append("Note: this project also has other unfinished goals; they "
                         "are not replaced by this one:")
            for item in others:
                lines.append(f"- {item.get('goal_id')} [{item.get('status')}]: "
                             f"{(item.get('goal_text') or '')[:160]}")
        if status in ("needs_human", "failed"):
            lines.append("")
            lines.append("This goal is currently stopped. Automatic advancement "
                         "will not resume it; a human must resume it explicitly.")
        elif status == "completed":
            lines.append("")
            lines.append("This goal is already completed; nothing new will be "
                         "dispatched.")
        else:
            lines.append("")
            lines.append("The LD goal runner will advance it automatically, one "
                         "bounded decision at a time, whenever the observed state "
                         "changes. Progress and verdicts come from the ledger; ask "
                         "me again later to read them.")
        lines.append("")
        if goal.get("max_decisions_total") or goal.get("max_tasks_total"):
            lines.append(
                "Lifetime budget: "
                f"{goal.get('max_decisions_total') or 'default'} decisions / "
                f"{goal.get('max_tasks_total') or 'default'} task submissions. It "
                "is stamped once and never extended by asking again.")
        else:
            lines.append("The lifetime budget is stamped when the LD first advances "
                         "this goal (bounded decisions and task submissions); it is "
                         "never extended by asking again.")
        return "\n".join(lines), {
            "project_id": project_id, "goal_id": goal_id, "goal_ref": goal_ref,
            "status": status, "reused": bool(existing),
            "max_decisions": goal.get("max_decisions_total"),
            "max_tasks": goal.get("max_tasks_total")}, [goal_id], None

    # ------------------------------------------------------------------ #
    # structured publication (console → LD goal)
    # ------------------------------------------------------------------ #
    def publish_goal(self, *, project_id: str, objective: str) -> dict[str, Any]:
        """Create or reuse the Goal for one explicitly submitted objective.

        This is **not** a new write intent and not a second execution path: it
        is ``submit_goal`` with the intent supplied by a structured form
        instead of a natural-language sentence, so no classifier runs and no
        model is called.  It therefore writes exactly one thing — a Goal row in
        ``LDGoalStore`` — through the same deterministic ``goal_identity`` as
        :meth:`_submit_goal`, which is what makes a console publication and a
        chat sentence with the same objective converge on one goal.

        What it deliberately does not do:

        * it never submits a WorkItem.  Only the LD, woken by the existing
          :class:`~ld.goal_runner.LDGoalRunner`, may call ``submit_task``;
        * it never seeds, resets or enlarges a budget.  A goal's lifetime budget
          is stamped by the runner's first advancement, and only an explicit
          human ``set_lifetime_budget`` can change it;
        * it never revives a terminal goal.  Asking again for a
          ``completed``/``failed``/``needs_human`` objective reports that status
          instead of pretending the work will continue.

        The returned ``next_step`` is a statement about *who acts next*, never a
        claim about progress or success.
        """
        owned_project = self._require_project(project_id)
        if not isinstance(objective, str):
            raise ChatValidationError("objective must be a string")
        goal_text = objective.strip()
        if not goal_text:
            raise ChatValidationError("objective must be a non-empty string")
        if len(goal_text) > MAX_GOAL_CHARS:
            # The objective *is* the goal identity, so shortening it would create
            # a different goal than the one the owner submitted.
            raise ChatValidationError(
                f"objective is {len(goal_text)} characters; the limit is "
                f"{MAX_GOAL_CHARS}. Shorten it — a truncated objective would be a "
                "different goal than the one you submitted.")

        goal_id, goal_ref = goal_identity(goal_text, owned_project)
        existing = self._goals.get(goal_id) or {}
        goal = existing or self._goals.get_or_create(
            goal_id, owned_project, goal_text, goal_ref)
        status = goal.get("status")
        if status in ("completed", "failed", "needs_human"):
            next_step = "goal_is_terminal"
        else:
            next_step = "waiting_for_ld_runner"
        return {
            "project_id": owned_project,
            "goal_id": goal_id,
            "goal_ref": goal_ref,
            "objective": goal_text,
            "goal_chars": len(goal_text),
            "status": status,
            "reused": bool(existing),
            "created": not existing,
            "next_step": next_step,
            "max_decisions_total": goal.get("max_decisions_total"),
            "max_tasks_total": goal.get("max_tasks_total"),
            "decision_count": int(goal.get("decision_count") or 0),
            "task_count": int(goal.get("task_count") or 0),
            "current_task_id": goal.get("current_task_id"),
            # Explicit, machine-readable statement of the remaining chain.  The
            # console renders it verbatim instead of inferring progress.
            "forwarding_chain": [
                "console -> LDChat.submit_goal (this call)",
                "LDGoalRunner wakes the LD when the observed state changes",
                "LD -> LDTools.submit_project_task -> ControlPlane",
                "Runtime dispatches the WorkItem to the Worker",
                "Ledger verdict is the only acceptance truth",
            ],
        }

    def stage_resume_goal(self, *, project_id: str, goal_id: str) -> dict[str, Any]:
        """Stage a resume for **one explicitly named goal** (console entry point).

        The Dashboard's "handle this stopped goal" button must not have to guess
        which goal the operator meant, and a chat sentence cannot: it resolves
        ``goal_id`` from conversation hints and would pick the first live goal of
        the project.  So this method takes the goal id from the caller and then
        runs the *existing* staging path (:meth:`_resume_goal`), which means:

        * the goal is validated to belong to the named project (refused otherwise);
        * the action is only staged — nothing changes until a later exact
          ``confirm`` turn is consumed by :meth:`_handle_confirmation`;
        * the pending action is bound to the same ``decision_count`` and stop
          signature as a chat-staged resume, so a stale confirmation is refused;
        * no budget is touched, no WorkItem is submitted, no state is written.

        A conversation is created (or reused) because that is where the durable
        pending action lives; the operator continues in it through the normal
        chat confirmation.
        """
        owned_project = self._require_project(project_id)
        goal = self._goals.get(goal_id) or {}
        if not goal:
            raise ChatPolicyError(f"no goal {goal_id}")
        if goal.get("project_id") != owned_project:
            raise ChatPolicyError(
                f"goal {goal_id} belongs to project {goal.get('project_id')}, "
                f"not {owned_project}")
        conversation = self._chats.create_conversation(project_id=owned_project)
        conversation_id = conversation["conversation_id"]
        self._chats.append_message(
            conversation_id, role="user",
            content=f"从 Dashboard 请求恢复 Goal {goal_id}（仅暂存，需二次确认）。")
        intent = ChatIntent(
            ChatIntentKind.RESUME_GOAL, owned_project, None, goal_id,
            "console requested a resume of this specific goal", {})
        answer, facts, goal_ids, pending = self._resume_goal(intent, conversation, "")
        turn = {"answer": answer, "facts": facts, "goal_ids": goal_ids,
                "pending_action": pending, "requires_confirmation": bool(pending),
                "staged_for_confirmation": bool(pending)}
        self._record_turn(conversation_id, intent, turn)
        return {"conversation_id": conversation_id, "intent": intent.to_dict(),
                "intent_source": "console_staged_resume", **turn}

    def _resume_goal(self, intent, conversation, message):
        goal = self._goals.get(intent.goal_id) or {}
        if not goal:
            raise ChatPolicyError(f"no goal {intent.goal_id}")
        project_id = self._require_project(
            intent.project_id or goal.get("project_id"))
        if goal.get("project_id") != project_id:
            raise ChatPolicyError(
                f"goal {intent.goal_id} belongs to project "
                f"{goal.get('project_id')}, not {project_id}")
        if goal.get("status") != "needs_human":
            return (f"Goal {intent.goal_id} is {goal.get('status')}, not "
                    "needs_human; there is nothing to resume."), \
                {"goal_id": intent.goal_id, "status": goal.get("status")}, \
                [intent.goal_id], None
        # The staged confirmation is bound to the *pause event*, not just the
        # goal id: ``decision_count`` advances on every applied step (including
        # a resume), so a later pause produced by a different problem can never
        # be cleared by this earlier confirmation.
        pending = {"kind": "resume_goal", "goal_id": intent.goal_id,
                   "project_id": project_id,
                   "goal_text": (goal.get("goal_text") or "")[:300],
                   "staged_at": time.time(),
                   "decision_count": int(goal.get("decision_count") or 0),
                   "stop_signature": _stop_signature(goal)}
        answer = (
            "这个 Goal 已停止，恢复前请你确认：\n"
            f"  项目名称：{self._project_label(project_id)}\n"
            f"  项目 ID：{project_id}\n"
            f"  Goal 正文：{goal.get('goal_text') or ''}\n"
            f"  目标 ID：{intent.goal_id}\n"
            f"上一步：{json.dumps(goal.get('last_decision') or {}, ensure_ascii=False, default=str)[:300]}\n\n"
            "回复 'confirm'（或 '确认'）才会恢复，回复 'cancel' 则保持停止。"
            "恢复不会增加该 Goal 的预算。本次确认只对这一次暂停有效。")
        return answer, {"goal_id": intent.goal_id,
                        "status": goal.get("status"),
                        "decision_count": pending["decision_count"],
                        "staged": True}, [intent.goal_id], pending

    # ------------------------------------------------------------------ #
    # confirmation of a staged write
    # ------------------------------------------------------------------ #
    def _handle_confirmation(self, conversation_id: str, message: str,
                             pending: dict, *,
                             routing: ProjectRouting,
                             requested_project: str | None = None) -> dict:
        decision = normalize_confirmation(message)
        if decision is None:
            # Any other sentence supersedes the staged action: never let a stale
            # approval fire later, from a different topic.
            self._chats.set_pending_action(conversation_id, None)
            intent, intent_meta = self._classify(message, conversation_id, routing)
            turn = self._dispatch(
                intent, self._chats.get_conversation(conversation_id) or {},
                message, intent_source=intent_meta, routing=routing)
            # Same rule as a normal turn: persist what actually happened.
            effective = turn.get("intent")
            if effective:
                intent = _intent_from_dict(effective) or intent
                turn = {key: value for key, value in turn.items()
                        if key != "intent"}
            self._record_turn(conversation_id, intent, turn)
            return {"conversation_id": conversation_id, "intent": intent.to_dict(),
                    "intent_source": intent_meta,
                    "superseded_pending_action": pending, **turn}

        # A confirmation may not be pointed at a different project than the one
        # that was staged.  Silently applying the staged action would create (or
        # resume) work in a project the operator just named as *not* the target;
        # applying nothing and saying so is the only honest answer.  The staged
        # action is left in place, so the operator can confirm the original one
        # or supersede it explicitly.  Bound conversations never reach here with
        # a foreign id (``handle`` refuses it earlier), which is what keeps their
        # historical behaviour unchanged.
        staged_project = pending.get("project_id")
        if requested_project and staged_project:
            wanted = self._resolve_project(requested_project)
            if wanted and wanted != self._resolve_project(staged_project):
                answer = (
                    f"我没有执行按下的确认：这次确认是针对项目 {staged_project} 的，"
                    f"而请求里指定的是 {wanted}。为避免在错误的项目上创建或恢复"
                    "目标，本次没有任何写入；原暂存操作仍然有效，可以用来确认"
                    "原项目，或发一条新消息覆盖它。")
                turn = {"answer": answer,
                        "facts": {"project_mismatch": True,
                                  "staged_project_id": staged_project,
                                  "requested_project_id": wanted,
                                  "pending": pending},
                        "goal_ids": [], "pending_action": pending,
                        "requires_confirmation": True}
                intent = ChatIntent(ChatIntentKind.CLARIFY, staged_project, None,
                                    pending.get("goal_id"),
                                    "confirmation addressed to a different project",
                                    {"question": answer})
                self._record_turn(conversation_id, intent, turn)
                return {"conversation_id": conversation_id,
                        "intent": intent.to_dict(),
                        "intent_source": "human_confirmation_project_mismatch",
                        "project_routing": routing._asdict(), **turn}

        # Consume the staged action atomically: of two concurrent confirmations
        # exactly one wins, the other sees nothing to apply.  Doing this *before*
        # the write is what makes "at most once" true rather than "usually once".
        consumed = self._chats.consume_pending_action(
            conversation_id, expected=pending)
        if consumed is None:
            answer = ("That confirmation no longer applies: the staged action was "
                      "already consumed or superseded. Nothing was changed. Ask "
                      "again if you still want it.")
            turn = {"answer": answer,
                    "facts": {"cancelled": True, "pending": pending,
                              "already_consumed": True},
                    "goal_ids": [], "pending_action": None,
                    "requires_confirmation": False}
            intent = ChatIntent(ChatIntentKind.CLARIFY, pending.get("project_id"),
                                None, pending.get("goal_id"),
                                "staged action was already consumed", {})
            self._record_turn(conversation_id, intent, turn)
            return {"conversation_id": conversation_id, "intent": intent.to_dict(),
                    "intent_source": "human_confirmation_stale", **turn}

        if decision == "deny":
            item = pending.get("goal_id")
            answer = (f"Cancelled. {item} was not applied and nothing changed.")
            turn = {"answer": answer,
                    "facts": {"cancelled": True, "pending": pending},
                    "goal_ids": [item] if item else [],
                    "pending_action": None, "requires_confirmation": False}
            intent = ChatIntent(ChatIntentKind.CLARIFY, pending.get("project_id"),
                                None, item,
                                "human declined the staged action",
                                {"question": answer})
            self._record_turn(conversation_id, intent, turn)
            return {"conversation_id": conversation_id, "intent": intent.to_dict(),
                    "intent_source": "human_confirmation_denied", **turn}

        kind = pending.get("kind")
        if kind == "submit_goal":
            return self._confirm_submit_goal(conversation_id, pending)
        if kind == "resume_goal":
            return self._confirm_resume_goal(conversation_id, pending)
        raise ChatPolicyError(f"unknown pending action {kind!r}")

    def _confirm_submit_goal(self, conversation_id: str, pending: dict) -> dict:
        project_id = self._require_project(pending.get("project_id"))
        goal_text = (pending.get("goal_text") or "").strip()
        if not goal_text:
            raise ChatPolicyError("staged goal has no objective; nothing was created")
        goal_id, goal_ref = goal_identity(goal_text, project_id)
        # The ID shown to the human must be the ID that gets created.  If they
        # disagree, the staged payload was tampered with or truncated somewhere,
        # and creating a *different* goal than the one confirmed is worse than
        # refusing.
        if pending.get("goal_id") and pending["goal_id"] != goal_id:
            raise ChatPolicyError(
                f"staged goal id {pending['goal_id']} does not match the objective "
                f"it would create ({goal_id}); nothing was created. Ask again to "
                "re-stage it.")
        existing = self._goals.get(goal_id) or {}
        goal = self._goals.get_or_create(goal_id, project_id, goal_text, goal_ref)
        answer = (f"Goal {goal_id} created for project {project_id}: {goal_text[:200]}"
                  + ("\n(It already existed and was reused.)" if existing else "")
                  + "\n\nThe runner will advance it automatically within its stamped "
                    "budget. Budgets are unchanged by this confirmation.")
        turn = {"answer": answer,
                "facts": {"project_id": project_id, "goal_id": goal_id,
                          "goal_ref": goal_ref, "status": goal.get("status"),
                          "reused": bool(existing), "confirmed_by_human": True},
                "goal_ids": [goal_id], "pending_action": None,
                "requires_confirmation": False}
        intent = ChatIntent(ChatIntentKind.SUBMIT_GOAL, project_id, None, goal_id,
                            "staged submit confirmed by the human owner",
                            {"goal": goal_text})
        self._record_turn(conversation_id, intent, turn, role="system")
        return {"conversation_id": conversation_id, "intent": intent.to_dict(),
                "intent_source": "human_confirmation", **turn}

    def _confirm_resume_goal(self, conversation_id: str, pending: dict) -> dict:
        goal_id = pending.get("goal_id")
        staged_count = pending.get("decision_count")
        current = self._goals.get(goal_id) or {}
        if not current:
            raise ChatPolicyError(f"no goal {goal_id}")
        # The confirmation is bound to the pause event that was staged.  Any
        # step since — including another terminal's resume — means this
        # confirmation refers to a pause that no longer exists.
        #
        # ``decision_count`` alone is not enough: a resume by someone else
        # followed by a *new* pause advances the count by two, and a goal that
        # was never advanced has count 0 both before and after.  So the stored
        # stop signature is compared as well; it identifies *why* the goal is
        # paused, which is what the human actually read.
        stale_reason = None
        if staged_count is not None and \
                int(current.get("decision_count") or 0) != int(staged_count):
            stale_reason = (
                f"it changed since I staged this (decision count {staged_count} -> "
                f"{current.get('decision_count')})")
        elif pending.get("stop_signature") and \
                pending["stop_signature"] != _stop_signature(current):
            stale_reason = (
                "it is paused for a different reason than the one I showed you")
        if stale_reason is not None:
            answer = (f"I did not resume {goal_id}: {stale_reason}. The "
                      "confirmation no longer refers to the pause you saw. Ask "
                      "again to re-stage it.")
            turn = {"answer": answer,
                    "facts": {"goal_id": goal_id, "resumed": False,
                              "stale_confirmation": True,
                              "staged_decision_count": staged_count,
                              "current_decision_count": current.get("decision_count"),
                              "staged_stop_signature": pending.get("stop_signature"),
                              "current_stop_signature": _stop_signature(current)},
                    "goal_ids": [goal_id], "pending_action": None,
                    "requires_confirmation": False}
            intent = ChatIntent(ChatIntentKind.RESUME_GOAL, pending.get("project_id"),
                                None, goal_id, "stale confirmation ignored", {})
            self._record_turn(conversation_id, intent, turn)
            return {"conversation_id": conversation_id, "intent": intent.to_dict(),
                    "intent_source": "human_confirmation_stale", **turn}
        try:
            goal = self._goals.resume(
                goal_id, note="resumed by the Human Owner through LD chat; "
                              "confirmed in an explicit follow-up turn")
        except GoalStoreError as exc:
            answer = (f"I could not resume {goal_id}: {exc}. Nothing was changed; "
                      "the goal state is unchanged.")
            turn = {"answer": answer, "facts": {"resumed": False,
                                                "error": str(exc)},
                    "goal_ids": [goal_id], "pending_action": None,
                    "requires_confirmation": False}
            intent = ChatIntent(ChatIntentKind.RESUME_GOAL, pending.get("project_id"),
                                None, goal_id, "confirmed resume failed", {})
            self._record_turn(conversation_id, intent, turn)
            return {"conversation_id": conversation_id, "intent": intent.to_dict(),
                    "intent_source": "human_confirmation", **turn}
        answer = (f"Goal {goal_id} resumed (status: {goal.get('status')}). The "
                  "runner will advance it automatically; budgets are unchanged.")
        turn = {"answer": answer,
                "facts": {"goal_id": goal_id, "status": goal.get("status"),
                          "resumed": True, "budget": {
                              "max_decisions": goal.get("max_decisions_total"),
                              "max_tasks": goal.get("max_tasks_total")}},
                "goal_ids": [goal_id], "pending_action": None,
                "requires_confirmation": False}
        intent = ChatIntent(ChatIntentKind.RESUME_GOAL, pending.get("project_id"),
                            None, goal_id, "confirmed by the human owner", {})
        self._record_turn(conversation_id, intent, turn, role="system")
        return {"conversation_id": conversation_id, "intent": intent.to_dict(),
                "intent_source": "human_confirmation", **turn}

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _record_turn(self, conversation_id: str, intent: ChatIntent,
                     turn: dict[str, Any], *, role: str = "ld") -> None:
        facts = turn.get("facts")
        routing = turn.get("project_routing")
        if isinstance(routing, dict) and routing.get("source"):
            # Persist the routing decision with the answer, including an
            # ``ambiguous`` one: "这个项目" must be able to see that the last
            # turn pointed at two projects instead of skipping back to an older
            # turn that named one.
            facts = dict(facts or {})
            facts["project_routing"] = routing
        self._chats.append_message(
            conversation_id, role=role, content=turn["answer"][:4000],
            intent=intent.to_dict(), facts=facts,
            goal_ids=turn.get("goal_ids") or [])
        self._chats.set_pending_action(conversation_id, turn.get("pending_action"))
        if self._fault_hook is not None:
            self._fault_hook("after_chat_turn")
