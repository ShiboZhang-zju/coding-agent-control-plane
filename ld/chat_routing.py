"""Intent classification, project routing, and outbound safety projection for LD Chat.

Extracted from :mod:`ld.chat` in Phase 4A.  Owns:
- :class:`IntentModel` and :class:`ProjectRouting`
- :class:`HeuristicIntentRouter` (deterministic question/quote/negation/condition/portfolio guards)
- Security projections (:func:`_looks_like_local_content`, :func:`_safe_history`)
- Project matching & routing helpers (:func:`match_projects`, :func:`routing_of_turn`,
  :func:`is_deterministic_portfolio_read`)
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, NamedTuple

from ld.chat_intent import (
    WRITE_INTENTS,
    ChatIntent,
    ChatIntentKind,
    ChatPolicyError,
    ChatValidationError,
    chat_intent_schema,
    parse_intent,
)

_SECURITY_DOMAINS = {"local", "shareable"}
_WORD_RE = re.compile(r"[A-Za-z0-9_\-]{3,}|[\u4e00-\u9fff]{2,}")

#: How many transcript turns the classifier sees.
CONVERSATION_WINDOW = 6

#: Characters per retained transcript turn in the classifier input.
HISTORY_CHARS = 240

#: Demonstrative references that may resolve to the project discussed earlier.
_PROJECT_REFERENCES = (
    "这个项目", "该项目", "此项目", "本项目", "同一个项目", "同一项目", "那个项目",
    "刚才那个", "刚刚那个", "刚才的项目", "上面的项目",
    "这个任务", "该任务", "这个目标", "该目标", "刚才的任务", "刚才的目标",
    "this project", "that project", "the project", "same project",
    "this task", "that task", "this goal", "that goal",
)

#: Wording that asks about the *registry* rather than about one project.
_REGISTRY_PHRASES = (
    "哪些项目", "所有项目", "项目列表", "几个项目", "有什么项目",
    "what projects", "which projects", "all projects", "list projects",
)

#: Write intents that may only run against one *resolved* project.
_PROJECT_BOUND_WRITES = frozenset(
    {ChatIntentKind.SUBMIT_GOAL, ChatIntentKind.RESUME_GOAL} & WRITE_INTENTS
)

#: State-changing vocabulary used ONLY to exclude a sentence from the
#: deterministic cross-project *read* fast path.
_PORTFOLIO_WRITE_MARKERS = (
    "提交", "创建", "新建", "发起", "派发", "恢复", "解封", "确认", "同意",
    "批准", "审批", "推进", "实现", "开始做", "submit", "create", "resume",
    "unblock", "approve", "deny", "dispatch", "implement", "build", "continue",
    "start",
)

#: Extra tripwire markers for obvious local-domain secrets/addresses.
_LOCAL_CONTENT_MARKERS = (
    "密钥", "秘钥", "密码", "口令", "令牌", "token", "secret", "password",
    "apikey", "api key", "api_key", "credential", "私钥", "证书",
    "内网", "内网地址", "数据库连接", "连接串", "dsn", ".env",
    "本地部署", "部署地址", "生产环境地址", "localhost", "127.0.0.1",
    "10.", "192.168.", "172.16.",
)


class IntentModel:
    """Protocol-like boundary for the classifier (no agent framework)."""

    def classify(self, chat_input: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return one JSON-shaped M4-D intent."""


class ProjectRouting(NamedTuple):
    """Where a single turn's project came from, and how sure we are."""

    project_id: str | None
    source: str
    candidates: tuple[str, ...] = ()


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


def _has_project_reference(message: str) -> bool:
    """True when the sentence points at a project previously discussed."""
    text = (message or "").lower()
    return any(marker in text for marker in _PROJECT_REFERENCES)


def _intent_from_dict(raw: Mapping[str, Any] | None) -> ChatIntent | None:
    """Rebuild a :class:`ChatIntent` from a handler-mapped dict."""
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
        dict(parameters) if isinstance(parameters, Mapping) else {},
    )


def _is_registry_question(message: str) -> bool:
    """True when the answer is the project list, which is not about one project."""
    text = (message or "").lower()
    return any(phrase in text for phrase in _REGISTRY_PHRASES)


def _is_portfolio_answer(kind, message: str) -> bool:
    """An answer that is legitimately about *every* project."""
    if kind is ChatIntentKind.PORTFOLIO_STATUS:
        return True
    if kind is ChatIntentKind.LIST_PROJECTS:
        return _is_registry_question(message)
    return False


def _looks_like_local_content(message: str) -> bool:
    """Extra tripwire: does this sentence obviously quote local content?"""
    text = (message or "").lower()
    if not text:
        return False
    return any(marker in text for marker in _LOCAL_CONTENT_MARKERS)


def _safe_history(
    messages: list[Mapping[str, Any]], *, domains: tuple[str, ...]
) -> list[dict[str, Any]]:
    """Build the classifier's transcript window without leaking content."""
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
                "note": (
                    "the owner's message text is withheld because this "
                    "model is not authorized for local-domain content, "
                    "which the owner may be quoting"
                ),
            })
            continue
        items.append({
            "role": role,
            "intent": intent,
            "goal_ids": list(message.get("goal_ids") or [])[:5],
            "content_omitted": True,
            "note": (
                "the LD's own answer is omitted: it may contain project "
                "knowledge or local-domain text"
            ),
        })
    return items


def routing_of_turn(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """The routing decision recorded for one stored turn, if any."""
    facts = row.get("facts") or {}
    record = facts.get("project_routing")
    if isinstance(record, dict) and record.get("source"):
        return record
    intent = row.get("intent") or {}
    legacy = {
        str(item)
        for item in (intent.get("project_id"), facts.get("project_id"))
        if item
    }
    if len(legacy) == 1:
        return {"source": "legacy", "project_id": legacy.pop()}
    if len(legacy) > 1:
        return {"source": "legacy", "candidates": sorted(legacy)}
    return None


def match_projects(message: str, projects: list[dict]) -> list[str]:
    """Every registered project whose id or name appears in the sentence."""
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


class HeuristicIntentRouter:
    """Deterministic, model-free router used when no endpoint is configured."""

    _SUBMIT = (
        "继续推进", "继续完善", "推进", "完成", "实现", "开始做", "start",
        "continue", "implement", "build",
    )
    _RESUME = ("恢复", "解封", "继续跑", "resume", "unblock")
    _KNOWLEDGE = (
        "为什么", "决策", "知识", "约定", "规范", "why", "decision",
        "convention", "knowledge",
    )
    _BLOCKERS = (
        "阻塞", "卡住", "需要我", "决定什么", "blocked", "blocker",
        "attention",
    )
    _GOAL = ("目标", "goal", "进度", "progress")
    _TASK = ("任务", "task")
    _LIST_PROJECTS = (
        "哪些项目", "所有项目", "项目列表", "几个项目", "what projects",
        "which projects", "all projects", "list projects",
    )

    _PORTFOLIO_STRONG = (
        "汇总", "各项目", "每个项目", "跨项目", "优先", "优先级",
        "需要我", "要我处理", "需要人工", "待我", "介入",
        "portfolio", "across projects", "every project",
        "priorit", "needs me",
    )
    _PORTFOLIO_WEAK = ("所有项目", "全部项目", "all projects")
    _PORTFOLIO_SECOND = (
        "未完成", "未结束", "没完成", "还在跑", "未达成", "遗留",
        "阻塞", "卡住", "进度", "风险", "优先", "需要",
        "unfinished", "outstanding", "blocked", "progress",
        "risk", "priorit", "open goals", "attention",
    )
    _PORTFOLIO_GOALS = (
        "未完成", "未结束", "没完成", "还在跑", "未达成", "遗留",
        "目标", "unfinished", "open goals", "outstanding", "goals",
    )
    _PORTFOLIO_ATTENTION = (
        "需要我", "要我处理", "需要人工", "待我", "处理什么",
        "介入", "阻塞", "卡住", "blocked", "needs me", "attention",
    )

    _QUESTION_MARKS = (
        "?", "？", "吗", "呢", "么", "是不是", "有没有", "如何",
        "怎么", "怎样", "为什么", "哪些", "哪个", "什么", "多少",
        "几", "谁", "是否", "能不能", "可不可以",
    )
    _QUESTION_EN = (
        "what", "which", "who", "when", "where", "why", "how",
        "is ", "are ", "does ", "did ", "has ", "have ", "can ",
        "could ", "should ", "any ",
    )
    _QUOTE_MARKS = (
        "“", "”", "「", "」", "‘", "’", '"', "'", "的意思", "是什么意思",
        "quote", "quoted", "word ",
    )
    _NEGATIONS = (
        "不要", "不用", "别", "先别", "暂不", "暂时不", "暂缓", "暂缓推进",
        "不需要", "不必", "请勿", "勿要", "勿", "禁止", "严禁", "不得",
        "不准", "不许", "停止", "取消", "暂停", "搁置", "搁",
        "don't", "do not", "not now", "never", "stop", "hold off",
        "on hold", "defer",
    )
    _PROHIBITION_STEMS = ("禁", "勿", "缓", "停", "搁置", "搁", "免", "罢")
    _IMPERATIVE_EN = ("please ", "go ahead", "let's ", "lets ")
    _CONDITIONAL = (
        "如果", "假如", "若", "待", "等", "在未", "在……之前", "之前",
        "审批", "批准", "通过后", "确认后", "unless", "if ", "after ",
        "before ", "once ", "pending",
    )

    def classify(self, chat_input: Mapping[str, Any]) -> Mapping[str, Any]:
        message = str(chat_input.get("message") or "")
        lowered = message.lower()
        projects = list(chat_input.get("projects") or [])
        conversation = chat_input.get("conversation") or {}
        project_id = self._routed_project(message, projects, conversation)
        task_id = self._match_id(message, chat_input.get("known_task_ids") or [])
        goal_id = (
            conversation.get("selected_goal_id")
            or chat_input.get("selected_goal_id")
        )

        is_question = self.is_question(message)
        mentions_verb = any(word in lowered for word in self._SUBMIT)

        routing = conversation.get("project_routing") or {}
        candidates = [str(item) for item in routing.get("candidates") or []]
        if routing.get("source") == "ambiguous" and mentions_verb and not is_question:
            return self._intent(
                "clarify",
                reason="ambiguous project for a write request",
                parameters={"question": (
                    "这可能指向多个项目（" + "、".join(candidates) + "）。"
                    "我没有创建任何目标。请指明项目名称或 ID。"
                )},
            )
        if (not is_question
                and any(word in lowered for word in self._RESUME) and project_id
                and goal_id):
            return self._intent(
                "resume_goal", project_id=project_id,
                goal_id=goal_id, reason="keyword: resume",
            )
        if self.is_portfolio_request(message) and not project_id:
            return self._intent(
                "portfolio_status", reason="aggregation over all projects",
                parameters={"focus": self._portfolio_focus(message)},
            )
        if is_question:
            return self._read_for_question(
                message, project_id=project_id,
                task_id=task_id, mentions_verb=mentions_verb,
            )
        if self.is_quoted_reference(message) and project_id:
            return self._intent(
                "knowledge_query", project_id=project_id,
                reason="reference to a term, not an instruction",
                parameters={"keywords": message},
            )
        if any(word in lowered for word in self._KNOWLEDGE) and project_id:
            return self._intent(
                "knowledge_query", project_id=project_id,
                reason="keyword: knowledge",
                parameters={"keywords": message},
            )
        if any(word in lowered for word in self._BLOCKERS) and project_id:
            return self._intent(
                "explain_blockers", project_id=project_id,
                reason="keyword: blockers",
            )
        if task_id:
            return self._intent(
                "task_status", project_id=project_id,
                task_id=task_id, reason="keyword: task id",
            )
        if mentions_verb and project_id:
            if self.is_negated(message) or self.is_conditional(message):
                return self._intent(
                    "clarify", project_id=project_id,
                    reason="instruction with a negation or a condition",
                    parameters={"question": (
                        "This sounds like it both mentions advancing the project "
                        "and qualifies it (a negation or a precondition), so I did "
                        "not start anything. If you want work to start, say it "
                        "directly ('推进 <项目>：<目标>'); if you want it held, say "
                        "'先不要推进'."
                    )},
                )
            return self._intent(
                "submit_goal", project_id=project_id,
                reason="keyword: advance the project",
                parameters={"goal": self._objective(message)},
            )
        if project_id and any(word in lowered for word in self._GOAL):
            return self._intent(
                "goal_status", project_id=project_id,
                reason="keyword: goal status",
            )
        if project_id and any(word in lowered for word in self._TASK):
            return self._intent(
                "project_status", project_id=project_id,
                reason="keyword: project status",
            )
        if mentions_verb and not project_id:
            known = "、".join(str(item.get("project_id")) for item in projects)
            return self._intent(
                "clarify", reason="write request without a resolved project",
                parameters={"question": (
                    "我需要知道这是哪个项目才能开始工作，因此没有创建任何目标。"
                    f"已注册项目：{known or '（无）'}。请说明项目名称或 ID。"
                )},
            )
        if project_id:
            return self._intent(
                "project_status", project_id=project_id,
                reason="default: project status",
            )
        return self._intent("list_projects", reason="default: no project named")

    @classmethod
    def is_question(cls, message: str) -> bool:
        text = message or ""
        lowered = text.lower()
        if any(mark in text for mark in cls._QUESTION_MARKS):
            return True
        return any(marker in lowered for marker in cls._QUESTION_EN)

    @classmethod
    def is_quoted_reference(cls, message: str) -> bool:
        text = message or ""
        if any(mark in text for mark in cls._QUOTE_MARKS):
            return True
        lowered = text.lower()
        return any(f'"{word}"' in lowered for word in cls._SUBMIT)

    @staticmethod
    def _directive_part(message: str) -> str:
        text = (message or "").strip()
        for separator in ("：", ":"):
            head, _, tail = text.partition(separator)
            if head.strip() and tail.strip():
                return head
        return text

    @classmethod
    def is_negated(cls, message: str) -> bool:
        directive = cls._directive_part(message)
        lowered = directive.lower()
        if any(word in lowered for word in cls._NEGATIONS):
            return True
        for verb in cls._SUBMIT:
            index = lowered.find(verb)
            while index != -1:
                prefix = lowered[max(0, index - 4):index]
                if any(stem in prefix for stem in cls._PROHIBITION_STEMS):
                    return True
                index = lowered.find(verb, index + 1)
        return False

    @classmethod
    def is_conditional(cls, message: str) -> bool:
        lowered = cls._directive_part(message).lower()
        return any(word in lowered for word in cls._CONDITIONAL)

    @classmethod
    def is_imperative_submission(cls, message: str) -> bool:
        text = message or ""
        lowered = text.lower()
        if cls.is_question(text) or cls.is_quoted_reference(text):
            return False
        if cls.is_negated(text) or cls.is_conditional(text):
            return False
        if any(word in lowered for word in cls._IMPERATIVE_EN):
            return True
        return any(word in lowered for word in cls._SUBMIT)

    @classmethod
    def _read_for_question(
        cls, message: str, *, project_id: str | None,
        task_id: str | None, mentions_verb: bool,
    ) -> dict[str, Any]:
        lowered = message.lower()
        if task_id:
            return cls._intent(
                "task_status", project_id=project_id,
                task_id=task_id, reason="question about a task id",
            )
        if any(word in lowered for word in cls._BLOCKERS) and project_id:
            return cls._intent(
                "explain_blockers", project_id=project_id,
                reason="question: blockers",
            )
        if any(word in lowered for word in cls._KNOWLEDGE) and project_id:
            return cls._intent(
                "knowledge_query", project_id=project_id,
                reason="question: knowledge",
                parameters={"keywords": message},
            )
        if not project_id:
            if any(word in lowered for word in cls._LIST_PROJECTS):
                return cls._intent(
                    "list_projects", reason="question: which projects exist",
                )
            return cls._intent(
                "clarify", reason="question without a project",
                parameters={
                    "question": "Which project should I look at? Add "
                                "its name or id and I will read its state.",
                },
            )
        if any(word in lowered for word in cls._GOAL) or mentions_verb:
            return cls._intent(
                "goal_status", project_id=project_id,
                reason="question about goal progress",
            )
        return cls._intent(
            "project_status", project_id=project_id,
            reason="question about project status",
        )

    @classmethod
    def is_portfolio_request(cls, message: str) -> bool:
        lowered = (message or "").lower()
        if any(word in lowered for word in cls._PORTFOLIO_STRONG):
            return True
        return (
            any(word in lowered for word in cls._PORTFOLIO_WEAK)
            and any(word in lowered for word in cls._PORTFOLIO_SECOND)
        )

    @classmethod
    def _portfolio_focus(cls, message: str) -> str:
        lowered = (message or "").lower()
        if any(word in lowered for word in cls._PORTFOLIO_ATTENTION):
            return "attention"
        if any(word in lowered for word in cls._PORTFOLIO_GOALS):
            return "goals"
        if "优先" in lowered or "priorit" in lowered:
            return "priority"
        return "summary"

    @staticmethod
    def _intent(
        kind: str, *, reason: str, project_id=None, task_id=None,
        goal_id=None, parameters=None,
    ) -> dict[str, Any]:
        return {
            "intent": kind, "project_id": project_id, "task_id": task_id,
            "goal_id": goal_id, "reason": reason,
            "parameters": dict(parameters or {}),
        }

    @staticmethod
    def _routed_project(
        message: str, projects: list[dict], conversation: Mapping[str, Any]
    ) -> str | None:
        routing = conversation.get("project_routing") or {}
        if routing:
            return routing.get("project_id")
        return (
            HeuristicIntentRouter._match_project(message, projects)
            or conversation.get("selected_project_id")
        )

    @staticmethod
    def _match_project(message: str, projects: list[dict]) -> str | None:
        lowered = message.lower()
        for project in projects:
            for candidate in (project.get("name"), project.get("project_id")):
                if candidate and str(candidate).lower() in lowered:
                    return project.get("project_id")
        return None

    @staticmethod
    def _objective(message: str) -> str:
        text = message.strip()
        for separator in ("：", ":"):
            head, _, tail = text.partition(separator)
            if tail.strip() and head.strip():
                return tail.strip()
        return text

    @staticmethod
    def _match_id(message: str, candidates: list[str]) -> str | None:
        for candidate in candidates:
            if candidate and candidate in message:
                return candidate
        return None


def is_deterministic_portfolio_read(message: str, routing: ProjectRouting) -> bool:
    """Whether this turn is an unambiguous cross-project read."""
    if routing.project_id is not None:
        return False
    if not HeuristicIntentRouter.is_portfolio_request(message):
        return False
    if HeuristicIntentRouter.is_imperative_submission(message):
        return False
    lowered = (message or "").lower()
    return not any(word in lowered for word in _PORTFOLIO_WRITE_MARKERS)


def route_project_turn(
    *,
    message: str,
    explicit_project_id: str | None,
    projects: list[dict],
    task_rows: list[dict],
    goal_rows: list[dict],
    recent_turns: list[Mapping[str, Any]],
) -> ProjectRouting:
    """Deterministically resolve which project one global turn refers to."""
    text = message or ""
    task_projects: list[str] = []
    for task in task_rows:
        tid = task.get("task_id")
        if tid and tid in text and task.get("project_id"):
            pid = str(task["project_id"])
            if pid not in task_projects:
                task_projects.append(pid)
    goal_projects: list[str] = []
    for goal in goal_rows:
        gid = goal.get("goal_id")
        if gid and gid in text and goal.get("project_id"):
            pid = str(goal["project_id"])
            if pid not in goal_projects:
                goal_projects.append(pid)
    named = match_projects(message, projects)

    clues: list[str] = []
    for pid in ([explicit_project_id] if explicit_project_id else []):
        if pid and pid not in clues:
            clues.append(pid)
    for pid in task_projects + goal_projects + named:
        if pid and pid not in clues:
            clues.append(pid)

    if len(clues) > 1:
        return ProjectRouting(None, "ambiguous", tuple(sorted(clues)))
    if len(clues) == 1:
        pid = clues[0]
        if explicit_project_id and pid == explicit_project_id:
            source = "selected"
        elif task_projects:
            source = "task"
        elif goal_projects:
            source = "goal"
        else:
            source = "named"
        return ProjectRouting(pid, source)
    if _has_project_reference(message):
        for row in reversed(recent_turns):
            record = routing_of_turn(row)
            if record is None:
                continue
            pid = record.get("project_id")
            if pid:
                return ProjectRouting(str(pid), "reference")
            candidates = tuple(
                sorted(str(item) for item in record.get("candidates") or ())
            )
            return ProjectRouting(None, "ambiguous", candidates)
        return ProjectRouting(None, "ambiguous", ())
    return ProjectRouting(None, "none")


def foreign_project_in_message(
    *,
    message: str,
    bound: str,
    projects: list[dict],
    task_rows: list[dict],
    goal_rows: list[dict],
) -> str | None:
    """Return another registered project referenced in ``message``, if any."""
    named = [item for item in match_projects(message, projects) if item != bound]
    if named:
        return named[0]
    text = message or ""
    t_projs = list(dict.fromkeys(
        str(t["project_id"]) for t in task_rows
        if t.get("task_id") and t["task_id"] in text and t.get("project_id")
    ))
    g_projs = list(dict.fromkeys(
        str(g["project_id"]) for g in goal_rows
        if g.get("goal_id") and g["goal_id"] in text and g.get("project_id")
    ))
    owner = (t_projs[0] if len(t_projs) == 1 else None) or (
        g_projs[0] if len(g_projs) == 1 else None
    )
    if owner and owner != bound:
        return owner
    return None


def resolve_write_project(
    intent: ChatIntent,
    routing: ProjectRouting,
    message: str,
    *,
    projects: list[dict],
    resolve_project,
    require_project,
) -> tuple[str | None, str | None]:
    """Resolve the single authoritative project for a write intent, or ask."""
    candidates = ", ".join(routing.candidates) or ", ".join(
        sorted(str(item.get("project_id")) for item in projects)
    )
    if routing.source == "ambiguous":
        return None, (
            "这可能是多个项目中的一个："
            f"{', '.join(routing.candidates)}。写操作需要确定唯一项目，"
            "我没有创建任何目标。请指明项目名称或 ID（例如"
            "「推进 <项目ID>：<目标>」）。"
        )
    if routing.project_id:
        resolved = require_project(routing.project_id)
        if intent.project_id and resolve_project(intent.project_id) != resolved:
            return None, (
                f"这一轮的项目归属已由确定性路由确定为 {resolved}，"
                "与模型给出的项目不一致，因此我没有创建任何目标。"
                f"如果确实要在 {intent.project_id} 上工作，请直接说明该项目。"
            )
        return resolved, None
    if _has_project_reference(message):
        return None, (
            "对话里还没有可以指向的项目（或指向了不止一个），所以我没有"
            "创建任何目标。请明确项目名称或 ID。"
        )
    if intent.project_id:
        return None, (
            "这一轮没有从你的话里确定目标项目（模型提到的 "
            f"{intent.project_id} 不能作为项目归属依据），因此我没有创建"
            f"任何目标。已注册项目：{candidates}。请明确说明项目名称或 ID。"
        )
    return None, (
        "这次请求没有指明项目，写操作需要确定的项目归属，因此我没有创建"
        f"任何目标。已注册项目：{candidates}。请说明是哪一个。"
    )


def classify_turn(
    *,
    message: str,
    conversation_id: str,
    routing: ProjectRouting,
    projects: list[dict],
    goals: list[dict],
    known_task_ids: list[str],
    recent_turns: list[Mapping[str, Any]],
    conversation_is_global: bool,
    domains: tuple[str, ...],
    model: Any | None,
) -> tuple[ChatIntent, str]:
    """Classify one chat turn through outbound safety gates + model/router."""
    project_id = routing.project_id
    project_rows = [
        {
            "project_id": item.get("project_id"),
            "active": item.get("active"),
            "context_version": item.get("context_version"),
            "task_count": item.get("task_count"),
            "verified": item.get("verified"),
            "rejected": item.get("rejected"),
            **({"name": item.get("name")} if "local" in domains else {}),
        }
        for item in projects
    ]
    selected_goal = None
    if goals:
        live = [
            goal for goal in goals
            if goal.get("status") in ("active", "waiting", "needs_human")
        ]
        selected_goal = (live or goals)[0]["goal_id"]

    local_authorized = "local" in domains
    withheld = (not local_authorized) or _looks_like_local_content(message)
    withhold_reason = (
        "model_not_authorized_for_local"
        if not local_authorized
        else "local_content_markers"
    )
    chat_input = {
        "schema_version": "m4-d.v1",
        "message": "" if withheld else message,
        "conversation": {
            "conversation_id": conversation_id,
            "selected_project_id": project_id,
            "selected_goal_id": selected_goal,
            "project_routing": {
                "source": routing.source,
                "project_id": routing.project_id,
                "candidates": list(routing.candidates),
            },
            "conversation_is_global": conversation_is_global,
            "recent_turns": _safe_history(recent_turns, domains=domains),
        },
        "projects": project_rows,
        "goals": goals,
        "known_task_ids": known_task_ids,
        "security": {
            "authorized_context_domains": list(domains),
            "project_names_included": "local" in domains,
            "message_withheld": withheld,
            "message_withheld_reason": withhold_reason if withheld else None,
            "note": (
                "Project roots, Effective Prompts, task text, the LD's "
                "own answer text and unapproved security domains are "
                "excluded. recent_turns carries the owner's words plus "
                "intent labels and ids only. message_withheld=true means "
                "the current message was not sent at all."
            ),
        },
        "rules": [
            "Return exactly one structured intent; never return code or commands.",
            "You cannot approve, deny, write project knowledge, or dispatch work.",
            "Use submit_goal only when the owner clearly asks to advance a project.",
            "Use resume_goal only for a goal in needs_human; the human confirms it.",
            "Use clarify when the request is ambiguous or names no project.",
            (
                "When project_routing.source is 'ambiguous', or is 'none' and the "
                "owner wants work started, return clarify naming the candidate "
                "projects: never pick one because it appeared first or was "
                "discussed before."
            ),
            (
                "A project named only by 'this project' is resolved from "
                "conversation.project_routing; do not substitute a different "
                "project."
            ),
        ],
        "intent_schema": chat_intent_schema(),
    }
    if model is None or withheld:
        local_input = dict(chat_input, message=message)
        raw = HeuristicIntentRouter().classify(local_input)
        return (
            parse_intent(raw),
            "local_only" if withheld else "heuristic_router",
        )
    if is_deterministic_portfolio_read(message, routing):
        local_input = dict(chat_input, message=message)
        raw = HeuristicIntentRouter().classify(local_input)
        if (isinstance(raw, Mapping)
                and raw.get("intent") == "portfolio_status"
                and not raw.get("project_id")
                and not raw.get("task_id")
                and not raw.get("goal_id")):
            try:
                return parse_intent(raw), "heuristic_router"
            except (ChatValidationError, ChatPolicyError):
                pass
    try:
        raw = model.classify(chat_input) if hasattr(model, "classify") else model(chat_input)
    except Exception as exc:  # noqa: BLE001 - transport boundary
        return (
            ChatIntent(
                ChatIntentKind.CLARIFY, None, None, None,
                f"intent classifier failed: {type(exc).__name__}",
                {"question": "I could not reach the LD model. Please retry, "
                             "or ask for a project status by name."},
            ),
            "model_unavailable",
        )
    try:
        return parse_intent(raw), "model"
    except ChatPolicyError:
        raise
    except ChatValidationError as exc:
        return (
            ChatIntent(
                ChatIntentKind.CLARIFY, None, None, None,
                f"intent rejected: {exc}",
                {"question": "I did not understand that as a "
                             "project-management request. Which "
                             "project should I look at?"},
            ),
            "invalid_model_intent",
        )


__all__ = [
    "CONVERSATION_WINDOW",
    "HISTORY_CHARS",
    "HeuristicIntentRouter",
    "IntentModel",
    "ProjectRouting",
    "_PROJECT_BOUND_WRITES",
    "_SECURITY_DOMAINS",
    "_has_project_reference",
    "_intent_from_dict",
    "_is_portfolio_answer",
    "_is_registry_question",
    "_looks_like_local_content",
    "_safe_history",
    "_tokens",
    "classify_turn",
    "foreign_project_in_message",
    "is_deterministic_portfolio_read",
    "match_projects",
    "resolve_write_project",
    "route_project_turn",
    "routing_of_turn",
]
