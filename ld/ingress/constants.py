"""Shared conversational ingress constants, routing types, and helpers."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any, NamedTuple

from ld.chat_intent import WRITE_INTENTS, ChatIntent, ChatIntentKind

_SECURITY_DOMAINS = {"local", "shareable"}
_WORD_RE = re.compile(r"[A-Za-z0-9_\-]{3,}|[\u4e00-\u9fff]{2,}")

#: How many transcript turns the classifier sees.  Bounded on purpose: the
#: conversation is a routing hint, never the source of a factual answer.
CONVERSATION_WINDOW = 6


class IntentModel:
    """Protocol-like boundary for the classifier (no agent framework)."""

    def classify(self, chat_input: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return one JSON-shaped M4-D intent."""


def _tokens(text: str) -> set[str]:
    out: set[str] = set()
    for match in _WORD_RE.finditer(text or ""):
        token = match.group(0).lower()
        if "\u4e00" <= token[0] <= "\u9fff":
            for index in range(len(token) - 1):
                out.add(token[index:index + 2])
        else:
            out.add(token)
    return out


def _stop_signature(goal: Mapping[str, Any]) -> str:
    """A stable fingerprint of *why* a goal is paused.

    Deliberately ``sha256`` and not the builtin ``hash()``: ``hash()`` of a
    string is randomized per interpreter, so a value persisted in a staged
    action would never match after a restart.  This signature is compared in
    :meth:`LDChat._confirm_resume_goal`, so it must be reproducible across
    processes and machines.
    """
    last = goal.get("last_decision") if isinstance(goal.get("last_decision"), dict) \
        else {}
    payload = {
        "status": goal.get("status"),
        "stop": last.get("stop"),
        "action": last.get("action"),
        "next_state": last.get("next_state"),
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


#: Characters per retained transcript turn in the classifier input.  Long
#: enough to keep the reference, short enough to bound the payload.
HISTORY_CHARS = 240

#: Demonstrative references that may resolve to the project discussed earlier in
#: *this* conversation ("这个项目", "继续刚才的任务").  Deliberately narrow: a write
#: is only allowed to inherit a project through one of these, never because a
#: project happens to be the most recently touched one in the ledger.
_PROJECT_REFERENCES = (
    "这个项目", "该项目", "此项目", "本项目", "同一个项目", "同一项目", "那个项目",
    "刚才那个", "刚刚那个", "刚才的项目", "上面的项目",
    "这个任务", "该任务", "这个目标", "该目标", "刚才的任务", "刚才的目标",
    "this project", "that project", "the project", "same project",
    "this task", "that task", "this goal", "that goal",
)


def _has_project_reference(message: str) -> bool:
    """True when the sentence points at a project previously discussed."""
    text = (message or "").lower()
    return any(marker in text for marker in _PROJECT_REFERENCES)


def _intent_from_dict(raw: Mapping[str, Any] | None) -> ChatIntent | None:
    """Rebuild a :class:`ChatIntent` from the dict a handler returned.

    Used only when a handler *re-mapped* the turn (a write that the routing
    refused is answered as a clarification).  The turn must be persisted and
    reported under the intent that actually happened, so this reconstructs the
    mapped intent rather than keeping the classifier's original one.  It never
    parses untrusted model output: the dict was built by this module.
    """
    if not isinstance(raw, Mapping):
        return None
    try:
        kind = ChatIntentKind(str(raw.get("intent")))
    except ValueError:
        return None
    parameters = raw.get("parameters")
    return ChatIntent(
        kind,
        raw.get("project_id"),
        raw.get("task_id"),
        raw.get("goal_id"),
        str(raw.get("reason") or "mapped by the LD"),
        dict(parameters) if isinstance(parameters, Mapping) else {})


#: Wording that asks about the *registry* rather than about one project.
_REGISTRY_PHRASES = (
    "哪些项目", "所有项目", "项目列表", "几个项目", "有什么项目",
    "what projects", "which projects", "all projects", "list projects",
)


def _is_registry_question(message: str) -> bool:
    """True when the answer is the project list, which is not about one project.

    Used to exempt ``list_projects`` from the "ambiguous routing cannot answer"
    rule: an ambiguity in the sentence does not matter when the answer is the
    whole registry anyway.
    """
    text = (message or "").lower()
    return any(phrase in text for phrase in _REGISTRY_PHRASES)


def _is_portfolio_answer(kind, message: str) -> bool:
    """An answer that is legitimately about *every* project.

    Two cases, and both are checked against the sentence rather than trusted
    from the classifier:

    * ``portfolio_status`` — its whole subject is the set of projects, so an
      ambiguous reference inside the sentence is irrelevant to it;
    * ``list_projects`` — only when the wording really asks for the registry,
      because an ambiguous sentence that merely got labelled ``list_projects``
      must still be refused rather than answered with a list.
    """
    from ld.chat_intent import ChatIntentKind as _Kind
    if kind is _Kind.PORTFOLIO_STATUS:
        return True
    if kind is _Kind.LIST_PROJECTS:
        return _is_registry_question(message)
    return False


#: Write intents that may only run against one *resolved* project.  ``clarify``
#: and the read intents are absent on purpose: reading a list of projects needs
#: no single target.
_PROJECT_BOUND_WRITES = frozenset(
    {ChatIntentKind.SUBMIT_GOAL, ChatIntentKind.RESUME_GOAL} & WRITE_INTENTS)


class ProjectRouting(NamedTuple):
    """Where a single turn's project came from, and how sure we are.

    ``source`` values, from strongest to weakest for *write* intents:

    * ``named``      — the sentence contains exactly one registered project's id
                       or name;
    * ``task``/``goal`` — the sentence contains a known task/goal id, whose owner
                       is authoritative;
    * ``reference``  — a demonstrative ("这个项目") with exactly one project
                       discussed in this conversation;
    * ``selected``   — the caller selected the project for this turn (bound
                       conversation or explicit ``project_id`` argument);
    * ``ambiguous``  — several projects could match, so ``candidates`` is
                       non-empty and ``project_id`` is ``None``;
    * ``none``       — nothing resolved it.

    Only the first four (plus ``selected``) may carry a write.  A turn whose
    routing is ``ambiguous`` or ``none`` must ask, never guess: "it was first in
    the list" / "we looked at it last" is not authority to start work.
    """

    project_id: str | None
    source: str
    candidates: tuple[str, ...] = ()


#: Hard ceiling for a goal objective.  A longer text is refused rather than
#: truncated: the objective *is* the goal's identity, so silently shortening it
#: would create a different goal than the one that was confirmed.
MAX_GOAL_CHARS = 2000

#: How many ledger work items one project may contribute to a report.  This is a
#: *safety* bound on a single read, not a "recent tasks" window: it is the largest
#: page the tools layer will serve, so an old rejection is still counted instead
#: of falling outside the 10-row ``recent_tasks`` window.  When the bound is
#: actually hit the report says so rather than presenting a partial count as
#: complete (see ``truncated`` in :meth:`LDChat._project_metrics`).
#:
#: It must not exceed the tools layer's own maximum: asking for more raises
#: ``ValueError``, and a swallowed exception here once turned every project's
#: task list into "empty" — the report then said "0 tasks" for a project with
#: rejected work.  A wrong number is worse than an error.
MAX_REPORTED_WORK_ITEMS = 200

#: Verdicts that mean "the control plane did not accept this artifact".  They are
#: *not* "blocked": nothing is waiting in a queue.  Mixing the two is what made
#: a global overview say "0 needing attention" while three rejected tasks and
#: five stopped goals were sitting in the ledger.
ABNORMAL_VERDICTS = ("rejected", "inconclusive")

#: State-changing vocabulary used ONLY to exclude a sentence from the
#: deterministic cross-project *read* fast path (:meth:`LDChat._classify`).
#: A false positive merely sends the turn back through the normal model +
#: strict-validation path, which is the safe direction.  ``完成`` is deliberately
#: absent: it is a substring of the read-only phrase ``未完成`` ("unfinished"),
#: so including it would reject the most common portfolio question.
_PORTFOLIO_WRITE_MARKERS = (
    "提交", "创建", "新建", "发起", "派发", "恢复", "解封", "确认", "同意",
    "批准", "审批", "推进", "实现", "开始做", "submit", "create", "resume",
    "unblock", "approve", "deny", "dispatch", "implement", "build", "continue",
    "start",
)

#: Goal statuses that are finished, so they are not "unfinished work".
TERMINAL_GOAL_STATUSES = ("completed", "cancelled", "failed")

#: Wording a recorded stop reason uses when a goal exhausted its lifetime
#: budget.  Matched against the *recorded* text only — a goal is never called
#: "budget exhausted" because no other reason matched.
BUDGET_STOP_MARKERS = ("lifetime decision budget exhausted",
                       "budget exhausted",
                       "budget_exhausted",
                       "decision budget")
#: Stop reasons this module understands well enough to describe.  Anything else
#: is reported verbatim and marked 待核查 rather than folded into a known cause.
KNOWN_STOP_REASONS = ("request_human", "human_required") + BUDGET_STOP_MARKERS


def _is_budget_stop(goal: Mapping[str, Any]) -> bool:
    """True only when the *recorded* reason says the budget ran out.

    The previous rule treated "not a ``request_human``" as synonymous with
    "budget exhausted", which silently relabelled ``invalid_model_decision``
    and every future/unknown reason.  Absence of evidence is not evidence of a
    particular cause, so this returns False for anything it cannot read.
    """
    reason = str(goal.get("stop_reason") or "").lower()
    if not reason:
        return False
    return any(marker in reason for marker in BUDGET_STOP_MARKERS)


def _is_known_stop_reason(reason: str) -> bool:
    """Whether a recorded reason is one this module can name confidently."""
    lowered = str(reason or "").lower()
    return any(marker in lowered for marker in KNOWN_STOP_REASONS)

#: Markers that a sentence is quoting project knowledge, credentials or other
#: local-domain content.  This is a conservative *detector*, not a redactor:
#: when it fires and the model is not authorized for ``local``, the turn falls
#: back to the deterministic router instead of sending the text anywhere.
_LOCAL_CONTENT_MARKERS = (
    "密钥", "秘钥", "密码", "口令", "令牌", "token", "secret", "password",
    "apikey", "api key", "api_key", "credential", "私钥", "证书",
    "内网", "内网地址", "数据库连接", "连接串", "dsn", ".env",
    "本地部署", "部署地址", "生产环境地址", "localhost", "127.0.0.1",
    "10.", "192.168.", "172.16.",
)


def _looks_like_local_content(message: str) -> bool:
    """Extra tripwire: does this sentence obviously quote local content?

    This is **not** the authorization boundary, and must never be used as one.
    Sensitivity cannot be proven by a word list: "t53 的客户内部代号是蓝鲸七号"
    carries internal information and matches nothing here.  The boundary is the
    model's explicit ``local`` authorization (see
    :meth:`LDChat._classify`); this function only adds a second check on top of
    it, for the case where an operator deliberately opted into raw sharing.

    It never edits the text: "auto-redaction" of a sentence whose meaning
    depends on the redacted span produces a confidently wrong answer *and* hides
    from the operator that nothing was sent.
    """
    text = (message or "").lower()
    if not text:
        return False
    return any(marker in text for marker in _LOCAL_CONTENT_MARKERS)


def _safe_history(messages: list[Mapping[str, Any]], *,
                  domains: tuple[str, ...]) -> list[dict[str, Any]]:
    """Build the classifier's transcript window without leaking content.

    The classifier only needs to know *what kind of thing* was just said.  What
    it must never receive is the body of an answer: ``knowledge_query`` renders
    project knowledge into the LD reply, and forwarding that reply verbatim to
    a model endpoint that is not authorized for ``local`` would be a leak that
    the per-field security projection (project names, prompts) does not cover.

    So an LD/system turn is reduced to its intent label plus the identifiers it
    referenced — never its prose.  The user's own turn is kept only when the
    model is authorized for ``local``; otherwise even that is reduced to a
    reference, because the owner routinely quotes project knowledge back ("那
    刚才那条部署约定是什么来着"): the quoted content would travel with the
    question, so the question is not automatically safe either.
    """
    local_ok = "local" in domains
    items: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        intent = (message.get("intent") or {}).get("intent")
        if role == "user" and local_ok:
            content = str(message.get("content") or "")
            items.append({"role": "user", "content": content[:HISTORY_CHARS]})
            continue
        if role == "user":
            items.append({
                "role": "user",
                "content_omitted": True,
                "chars": len(str(message.get("content") or "")),
                "note": ("the owner's message text is withheld because this "
                         "model is not authorized for local-domain content, "
                         "which the owner may be quoting"),
            })
            continue
        items.append({
            "role": role,
            "intent": intent,
            "goal_ids": list(message.get("goal_ids") or [])[:5],
            "content_omitted": True,
            "note": ("the LD's own answer is omitted: it may contain project "
                     "knowledge or local-domain text"),
        })
    return items
