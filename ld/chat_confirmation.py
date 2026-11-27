"""Staged write confirmation state machine for LD Chat (submit_goal / resume_goal).

Extracted from :mod:`ld.chat` in Phase 4A.  Enforces:
- Objective length ceiling (:data:`MAX_GOAL_CHARS`, never silent truncation)
- Cross-process stable pause fingerprint (:func:`_stop_signature` using sha256)
- Atomic pending-action consumption via ``LDChatStore.consume_pending_action``
- Zero budget mutation on confirmation or resume
"""
from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from typing import Any

from ld.chat_intent import ChatIntent, ChatIntentKind, ChatPolicyError
from ld.chat_routing import ProjectRouting, _intent_from_dict
from ld.chat_store import LDChatStore, normalize_confirmation
from ld.goal_store import GoalStoreError, goal_identity

#: Hard ceiling for a goal objective (identity is derived from full text).
MAX_GOAL_CHARS = 2000


def _stop_signature(goal: Mapping[str, Any]) -> str:
    """Cross-process stable sha256 fingerprint of *why* a goal is paused."""
    last = (
        goal.get("last_decision")
        if isinstance(goal.get("last_decision"), dict)
        else {}
    )
    payload = {
        "status": goal.get("status"),
        "stop": last.get("stop"),
        "action": last.get("action"),
        "next_state": last.get("next_state"),
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def build_staged_submit_pending(
    *, project_id: str, goal_id: str, goal_ref: str, goal_text: str, reason: str
) -> dict[str, Any]:
    return {
        "kind": "submit_goal",
        "goal_id": goal_id,
        "goal_ref": goal_ref,
        "project_id": project_id,
        "goal_text": goal_text,
        "staged_at": time.time(),
        "origin": (reason or "")[:200],
    }


def build_staged_resume_pending(
    *, project_id: str, goal_id: str, goal: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "kind": "resume_goal",
        "goal_id": goal_id,
        "project_id": project_id,
        "goal_text": (goal.get("goal_text") or "")[:300],
        "staged_at": time.time(),
        "decision_count": int(goal.get("decision_count") or 0),
        "stop_signature": _stop_signature(goal),
    }


def confirm_submit_goal(
    *,
    conversation_id: str,
    pending: dict[str, Any],
    goals,
    require_project: Callable[[str | None], str],
    record_turn: Callable[..., None],
) -> dict[str, Any]:
    project_id = require_project(pending.get("project_id"))
    goal_text = (pending.get("goal_text") or "").strip()
    if not goal_text:
        raise ChatPolicyError("staged goal has no objective; nothing was created")
    goal_id, goal_ref = goal_identity(goal_text, project_id)
    if pending.get("goal_id") and pending["goal_id"] != goal_id:
        raise ChatPolicyError(
            f"staged goal id {pending['goal_id']} does not match the objective "
            f"it would create ({goal_id}); nothing was created. Ask again to "
            "re-stage it."
        )
    existing = goals.get(goal_id) or {}
    goal = goals.get_or_create(goal_id, project_id, goal_text, goal_ref)
    answer = (
        f"Goal {goal_id} created for project {project_id}: {goal_text[:200]}"
        + ("\n(It already existed and was reused.)" if existing else "")
        + "\n\nThe runner will advance it automatically within its stamped "
          "budget. Budgets are unchanged by this confirmation."
    )
    turn = {
        "answer": answer,
        "facts": {
            "project_id": project_id, "goal_id": goal_id,
            "goal_ref": goal_ref, "status": goal.get("status"),
            "reused": bool(existing), "confirmed_by_human": True,
        },
        "goal_ids": [goal_id],
        "pending_action": None,
        "requires_confirmation": False,
    }
    intent = ChatIntent(
        ChatIntentKind.SUBMIT_GOAL, project_id, None, goal_id,
        "staged submit confirmed by the human owner",
        {"goal": goal_text},
    )
    record_turn(conversation_id, intent, turn, role="system")
    return {
        "conversation_id": conversation_id,
        "intent": intent.to_dict(),
        "intent_source": "human_confirmation",
        **turn,
    }


def confirm_resume_goal(
    *,
    conversation_id: str,
    pending: dict[str, Any],
    goals,
    record_turn: Callable[..., None],
) -> dict[str, Any]:
    goal_id = pending.get("goal_id")
    staged_count = pending.get("decision_count")
    current = goals.get(goal_id) or {}
    if not current:
        raise ChatPolicyError(f"no goal {goal_id}")
    stale_reason = None
    if staged_count is not None and int(current.get("decision_count") or 0) != int(staged_count):
        stale_reason = (
            f"it changed since I staged this (decision count {staged_count} -> "
            f"{current.get('decision_count')})"
        )
    elif pending.get("stop_signature") and pending["stop_signature"] != _stop_signature(current):
        stale_reason = "it is paused for a different reason than the one I showed you"
    if stale_reason is not None:
        answer = (
            f"I did not resume {goal_id}: {stale_reason}. The "
            "confirmation no longer refers to the pause you saw. Ask "
            "again to re-stage it."
        )
        turn = {
            "answer": answer,
            "facts": {
                "goal_id": goal_id, "resumed": False,
                "stale_confirmation": True,
                "staged_decision_count": staged_count,
                "current_decision_count": current.get("decision_count"),
                "staged_stop_signature": pending.get("stop_signature"),
                "current_stop_signature": _stop_signature(current),
            },
            "goal_ids": [goal_id],
            "pending_action": None,
            "requires_confirmation": False,
        }
        intent = ChatIntent(
            ChatIntentKind.RESUME_GOAL, pending.get("project_id"),
            None, goal_id, "stale confirmation ignored", {},
        )
        record_turn(conversation_id, intent, turn)
        return {
            "conversation_id": conversation_id,
            "intent": intent.to_dict(),
            "intent_source": "human_confirmation_stale",
            **turn,
        }
    try:
        goal = goals.resume(
            goal_id,
            note="resumed by the Human Owner through LD chat; "
                 "confirmed in an explicit follow-up turn",
        )
    except GoalStoreError as exc:
        answer = (
            f"I could not resume {goal_id}: {exc}. Nothing was changed; "
            "the goal state is unchanged."
        )
        turn = {
            "answer": answer,
            "facts": {"resumed": False, "error": str(exc)},
            "goal_ids": [goal_id],
            "pending_action": None,
            "requires_confirmation": False,
        }
        intent = ChatIntent(
            ChatIntentKind.RESUME_GOAL, pending.get("project_id"),
            None, goal_id, "confirmed resume failed", {},
        )
        record_turn(conversation_id, intent, turn)
        return {
            "conversation_id": conversation_id,
            "intent": intent.to_dict(),
            "intent_source": "human_confirmation",
            **turn,
        }
    answer = (
        f"Goal {goal_id} resumed (status: {goal.get('status')}). The "
        "runner will advance it automatically; budgets are unchanged."
    )
    turn = {
        "answer": answer,
        "facts": {
            "goal_id": goal_id,
            "status": goal.get("status"),
            "resumed": True,
            "budget": {
                "max_decisions": goal.get("max_decisions_total"),
                "max_tasks": goal.get("max_tasks_total"),
            },
        },
        "goal_ids": [goal_id],
        "pending_action": None,
        "requires_confirmation": False,
    }
    intent = ChatIntent(
        ChatIntentKind.RESUME_GOAL, pending.get("project_id"),
        None, goal_id, "confirmed by the human owner", {},
    )
    record_turn(conversation_id, intent, turn, role="system")
    return {
        "conversation_id": conversation_id,
        "intent": intent.to_dict(),
        "intent_source": "human_confirmation",
        **turn,
    }


def handle_confirmation(
    *,
    conversation_id: str,
    message: str,
    pending: dict[str, Any],
    routing: ProjectRouting,
    requested_project: str | None,
    chats: LDChatStore,
    goals,
    resolve_project: Callable[[str | None], str | None],
    require_project: Callable[[str | None], str],
    classify_fn: Callable[[str, str, ProjectRouting], tuple[ChatIntent, str]],
    dispatch_fn: Callable[..., dict[str, Any]],
    record_turn: Callable[..., None],
) -> dict[str, Any]:
    """Process a follow-up message when a conversation has a staged action."""
    decision = normalize_confirmation(message)
    if decision is None:
        chats.set_pending_action(conversation_id, None)
        intent, intent_meta = classify_fn(message, conversation_id, routing)
        turn = dispatch_fn(
            intent, chats.get_conversation(conversation_id) or {},
            message, intent_source=intent_meta, routing=routing,
        )
        effective = turn.get("intent")
        if effective:
            intent = _intent_from_dict(effective) or intent
            turn = {key: value for key, value in turn.items() if key != "intent"}
        record_turn(conversation_id, intent, turn)
        return {
            "conversation_id": conversation_id,
            "intent": intent.to_dict(),
            "intent_source": intent_meta,
            "superseded_pending_action": pending,
            **turn,
        }

    staged_project = pending.get("project_id")
    if requested_project and staged_project:
        wanted = resolve_project(requested_project)
        if wanted and wanted != resolve_project(staged_project):
            answer = (
                f"我没有执行按下的确认：这次确认是针对项目 {staged_project} 的，"
                f"而请求里指定的是 {wanted}。为避免在错误的项目上创建或恢复"
                "目标，本次没有任何写入；原暂存操作仍然有效，可以用来确认"
                "原项目，或发一条新消息覆盖它。"
            )
            turn = {
                "answer": answer,
                "facts": {
                    "project_mismatch": True,
                    "staged_project_id": staged_project,
                    "requested_project_id": wanted,
                    "pending": pending,
                },
                "goal_ids": [],
                "pending_action": pending,
                "requires_confirmation": True,
            }
            intent = ChatIntent(
                ChatIntentKind.CLARIFY, staged_project, None,
                pending.get("goal_id"),
                "confirmation addressed to a different project",
                {"question": answer},
            )
            record_turn(conversation_id, intent, turn)
            return {
                "conversation_id": conversation_id,
                "intent": intent.to_dict(),
                "intent_source": "human_confirmation_project_mismatch",
                "project_routing": routing._asdict(),
                **turn,
            }

    consumed = chats.consume_pending_action(conversation_id, expected=pending)
    if consumed is None:
        answer = (
            "That confirmation no longer applies: the staged action was "
            "already consumed or superseded. Nothing was changed. Ask "
            "again if you still want it."
        )
        turn = {
            "answer": answer,
            "facts": {
                "cancelled": True, "pending": pending, "already_consumed": True,
            },
            "goal_ids": [],
            "pending_action": None,
            "requires_confirmation": False,
        }
        intent = ChatIntent(
            ChatIntentKind.CLARIFY, pending.get("project_id"),
            None, pending.get("goal_id"),
            "staged action was already consumed", {},
        )
        record_turn(conversation_id, intent, turn)
        return {
            "conversation_id": conversation_id,
            "intent": intent.to_dict(),
            "intent_source": "human_confirmation_stale",
            **turn,
        }

    if decision == "deny":
        item = pending.get("goal_id")
        answer = f"Cancelled. {item} was not applied and nothing changed."
        turn = {
            "answer": answer,
            "facts": {"cancelled": True, "pending": pending},
            "goal_ids": [item] if item else [],
            "pending_action": None,
            "requires_confirmation": False,
        }
        intent = ChatIntent(
            ChatIntentKind.CLARIFY, pending.get("project_id"),
            None, item, "human declined the staged action",
            {"question": answer},
        )
        record_turn(conversation_id, intent, turn)
        return {
            "conversation_id": conversation_id,
            "intent": intent.to_dict(),
            "intent_source": "human_confirmation_denied",
            **turn,
        }

    kind = pending.get("kind")
    if kind == "submit_goal":
        return confirm_submit_goal(
            conversation_id=conversation_id,
            pending=pending,
            goals=goals,
            require_project=require_project,
            record_turn=record_turn,
        )
    if kind == "resume_goal":
        return confirm_resume_goal(
            conversation_id=conversation_id,
            pending=pending,
            goals=goals,
            record_turn=record_turn,
        )
    raise ChatPolicyError(f"unknown pending action {kind!r}")


__all__ = [
    "MAX_GOAL_CHARS",
    "_stop_signature",
    "build_staged_resume_pending",
    "build_staged_submit_pending",
    "confirm_resume_goal",
    "confirm_submit_goal",
    "handle_confirmation",
]
