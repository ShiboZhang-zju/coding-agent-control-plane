"""Deterministic local keyword/grammar intent router (model-free fallback)."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

class HeuristicIntentRouter:
    """Deterministic, model-free router used when no endpoint is configured.

    It exists so the conversational surface is usable (and testable) without an
    LLM.  It is deliberately shallow: it recognises the document-level intents
    and otherwise asks a clarifying question instead of guessing a write.
    ``LDChat`` labels every answer with ``intent_source`` so nobody mistakes a
    keyword match for a model decision.

    Safety ordering (M4-D audit P0-1) — the reason this is more than keyword
    matching:

    1. **A question is never a write.**  "这个项目的任务完成了吗？" contains 完成;
       a naive verb match turned it into a Goal that the Runtime then advanced.
       Interrogative form therefore wins over every verb, and a submit-looking
       question is answered as a status read.
    2. **A quoted or negated verb is not an instruction.**  "“实现”是什么意思"
       and "先不要推进" talk *about* a verb rather than issuing it.
    3. **Only then** may a verb mean "do it", and even then ``LDChat`` stages a
       model-proposed ``submit_goal`` for confirmation unless this router
       independently agrees the sentence is an imperative
       (:meth:`is_imperative_submission`).
    """

    _SUBMIT = ("继续推进", "继续完善", "推进", "完成", "实现", "开始做", "start",
               "continue", "implement", "build")
    _RESUME = ("恢复", "解封", "继续跑", "resume", "unblock")
    _KNOWLEDGE = ("为什么", "决策", "知识", "约定", "规范", "why", "decision",
                  "convention", "knowledge")
    _BLOCKERS = ("阻塞", "卡住", "需要我", "决定什么", "blocked", "blocker",
                 "attention")
    _GOAL = ("目标", "goal", "进度", "progress")
    _TASK = ("任务", "task")
    #: A question about the registry rather than about one project.
    _LIST_PROJECTS = ("哪些项目", "所有项目", "项目列表", "几个项目", "what projects",
                      "which projects", "all projects", "list projects")

    #: Unambiguous aggregation words: on their own they already mean "more than
    #: one project", so they are a portfolio request by themselves.
    _PORTFOLIO_STRONG = ("汇总", "各项目", "每个项目", "跨项目", "优先", "优先级",
                         "需要我", "要我处理", "需要人工", "待我", "介入",
                         "portfolio", "across projects", "every project",
                         "priorit", "needs me")
    #: Words that may mean "all projects" *or* merely introduce the topic.  They
    #: only count when a second signal says the sentence aggregates (e.g.
    #: "所有项目有哪些未完成目标" vs "现在有哪些项目").  Recognising the bare
    #: "所有项目" as aggregation would turn the registry question into a report.
    _PORTFOLIO_WEAK = ("所有项目", "全部项目", "all projects")
    #: Second signals that make a weak phrase an aggregation request.
    _PORTFOLIO_SECOND = ("未完成", "未结束", "没完成", "还在跑", "未达成", "遗留",
                         "阻塞", "卡住", "进度", "风险", "优先", "需要",
                         "unfinished", "outstanding", "blocked", "progress",
                         "risk", "priorit", "open goals", "attention")
    #: Phrases that select ``focus=goals`` / ``focus=attention``.
    _PORTFOLIO_GOALS = ("未完成", "未结束", "没完成", "还在跑", "未达成", "遗留",
                        "目标", "unfinished", "open goals", "outstanding", "goals")
    _PORTFOLIO_ATTENTION = ("需要我", "要我处理", "需要人工", "待我", "处理什么",
                            "介入", "阻塞", "卡住", "blocked", "needs me",
                            "attention")

    #: Interrogative markers (CJK and English).  Presence of any of these means
    #: the turn asks something; it can never be executed as an instruction.
    _QUESTION_MARKS = ("?", "？", "吗", "呢", "么", "是不是", "有没有", "如何",
                       "怎么", "怎样", "为什么", "哪些", "哪个", "什么", "多少",
                       "几", "谁", "是否", "能不能", "可不可以")
    _QUESTION_EN = ("what", "which", "who", "when", "where", "why", "how",
                    "is ", "are ", "does ", "did ", "has ", "have ", "can ",
                    "could ", "should ", "any ")
    #: Quoting or meta-discussion of a verb ("“实现”是什么意思", 'the word implement').
    _QUOTE_MARKS = ("“", "”", "「", "」", "‘", "’", '"', "'", "的意思", "是什么意思",
                    "quote", "quoted", "word ")
    #: Negation / deferral / prohibition words.  This list cannot be exhaustive
    #: (暂缓/请勿/禁止 were all missing), which is why :meth:`is_negated` also
    #: applies the structural rules below.  Treat this as the fast path, not as
    #: the definition.
    _NEGATIONS = ("不要", "不用", "别", "先别", "暂不", "暂时不", "暂缓", "暂缓推进",
                  "不需要", "不必", "请勿", "勿要", "勿", "禁止", "严禁", "不得",
                  "不准", "不许", "停止", "取消", "暂停", "搁置", "搁",
                  "don't", "do not", "not now", "never", "stop", "hold off",
                  "on hold", "defer")
    #: Structural prohibition stems: a prohibition character standing directly in
    #: front of a submit verb ("禁止推进", "请勿继续推进", "暂缓推进", "搁置实现")
    #: is caught even when the exact wording is not in ``_NEGATIONS``.
    _PROHIBITION_STEMS = ("禁", "勿", "缓", "停", "搁置", "搁", "免", "罢")
    #: Phrases that make a sentence a new instruction rather than a question
    #: about an existing goal (imperative voice).
    _IMPERATIVE_EN = ("please ", "go ahead", "let's ", "lets ")

    def classify(self, chat_input: Mapping[str, Any]) -> Mapping[str, Any]:
        message = str(chat_input.get("message") or "")
        lowered = message.lower()
        projects = list(chat_input.get("projects") or [])
        conversation = chat_input.get("conversation") or {}
        project_id = self._routed_project(message, projects, conversation)
        task_id = self._match_id(message, chat_input.get("known_task_ids") or [])
        goal_id = (conversation.get("selected_goal_id")
                   or chat_input.get("selected_goal_id"))

        is_question = self.is_question(message)
        mentions_verb = any(word in lowered for word in self._SUBMIT)

        routing = conversation.get("project_routing") or {}
        candidates = [str(item) for item in routing.get("candidates") or []]
        if routing.get("source") == "ambiguous" and mentions_verb and not is_question:
            # Several projects could be meant and the owner asked for work.  The
            # deterministic answer is "which one?", never the first candidate.
            return self._intent(
                "clarify",
                reason="ambiguous project for a write request",
                parameters={"question": (
                    "这可能指向多个项目（" + "、".join(candidates) + "）。"
                    "我没有创建任何目标。请指明项目名称或 ID。")})
        # 1. Resume is a read-only staging request, and safe to recognise before
        #    the question guard (it never applies without an explicit confirm).
        if (not is_question
                and any(word in lowered for word in self._RESUME) and project_id
                and goal_id):
            return self._intent("resume_goal", project_id=project_id,
                                goal_id=goal_id, reason="keyword: resume")
        # 2. A cross-project request is a read that needs *no* single project.
        #    Checked before the question branch because these requests are
        #    usually phrased as questions ("所有项目有哪些未完成目标？") and the
        #    question branch would otherwise answer them as a clarification or
        #    as one project's status.  Only fires when no project resolved: an
        #    explicit "ACP-Development 的汇总" stays a single-project read.
        if self.is_portfolio_request(message) and not project_id:
            return self._intent(
                "portfolio_status", reason="aggregation over all projects",
                parameters={"focus": self._portfolio_focus(message)})
        # 3. A question about a verb is answered by reading state, never by
        #    creating work.  This is the P0-1 fix.
        if is_question:
            return self._read_for_question(message, project_id=project_id,
                                          task_id=task_id,
                                          mentions_verb=mentions_verb)
        if self.is_quoted_reference(message) and project_id:
            return self._intent(
                "knowledge_query", project_id=project_id,
                reason="reference to a term, not an instruction",
                parameters={"keywords": message})
        if any(word in lowered for word in self._KNOWLEDGE) and project_id:
            return self._intent(
                "knowledge_query", project_id=project_id,
                reason="keyword: knowledge",
                parameters={"keywords": message})
        if any(word in lowered for word in self._BLOCKERS) and project_id:
            return self._intent("explain_blockers", project_id=project_id,
                                reason="keyword: blockers")
        if task_id:
            return self._intent("task_status", project_id=project_id,
                                task_id=task_id, reason="keyword: task id")
        # 3. A verb only becomes an instruction after the guards above.  A verb
        #    wrapped in a negation or a condition is neither an instruction nor
        #    a question: ask which it is instead of guessing either way.  Note
        #    that the refusal is *not* silently downgraded to a status read —
        #    "先不要在未审批通过前继续推进" is about starting work, so answering
        #    "here is the project status" would misread the intent.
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
                        "'先不要推进'.")})
            return self._intent("submit_goal", project_id=project_id,
                                reason="keyword: advance the project",
                                parameters={"goal": self._objective(message)})
        if project_id and any(word in lowered for word in self._GOAL):
            return self._intent("goal_status", project_id=project_id,
                                reason="keyword: goal status")
        if project_id and any(word in lowered for word in self._TASK):
            return self._intent("project_status", project_id=project_id,
                                reason="keyword: project status")
        if mentions_verb and not project_id:
            # A write request that identifies no project is a question for the
            # human, not an excuse to read the project list or to pick one.  The
            # candidates come from the registry so the human can answer without
            # guessing at ids.
            known = "、".join(str(item.get("project_id")) for item in projects)
            return self._intent(
                "clarify", reason="write request without a resolved project",
                parameters={"question": (
                    "我需要知道这是哪个项目才能开始工作，因此没有创建任何目标。"
                    f"已注册项目：{known or '（无）'}。请说明项目名称或 ID。")})
        if project_id:
            return self._intent("project_status", project_id=project_id,
                               reason="default: project status")
        return self._intent("list_projects", reason="default: no project named")

    # -- guards --------------------------------------------------------- #
    @classmethod
    def is_question(cls, message: str) -> bool:
        """True when the sentence asks something rather than requesting work."""
        text = message or ""
        lowered = text.lower()
        if any(mark in text for mark in cls._QUESTION_MARKS):
            return True
        return any(marker in lowered for marker in cls._QUESTION_EN)

    @classmethod
    def is_quoted_reference(cls, message: str) -> bool:
        """True when a verb appears as a quoted term being discussed."""
        text = message or ""
        if any(mark in text for mark in cls._QUOTE_MARKS):
            return True
        lowered = text.lower()
        return any(f'"{word}"' in lowered for word in cls._SUBMIT)

    #: Conditions/permissions attached to an instruction.  "先不要在未审批通过前
    #: 继续推进" is not a refusal *and* not an unconditional request: it depends
    #: on an approval that has not happened.  Such a sentence must not create
    #: work on its own.
    _CONDITIONAL = ("如果", "假如", "若", "待", "等", "在未", "在……之前", "之前",
                    "审批", "批准", "通过后", "确认后", "unless", "if ", "after ",
                    "before ", "once ", "pending")

    @staticmethod
    def _directive_part(message: str) -> str:
        """The part of the sentence that *issues* the instruction.

        "在 t53chat 完成这件事：…，不要用 git_clean" has a directive head and an
        objective body; a negation inside the body constrains *how* the work is
        done, it does not refuse the work.  Splitting them is what lets the
        strict negation rule below coexist with well-specified requests.
        """
        text = (message or "").strip()
        for separator in ("：", ":"):
            head, _, tail = text.partition(separator)
            if head.strip() and tail.strip():
                return head
        return text

    @classmethod
    def is_negated(cls, message: str) -> bool:
        """True when the *directive* is negated or prohibited.

        This used to be a proximity window after a negation word (6 chars), which
        was fragile in exactly the way the re-audit predicted: "先不要在未审批
        通过前继续推进 t53 项目" puts 继续推进 more than six characters after 不要
        and would have become a real Goal.  Widening the window only moves the
        counterexample, so the rule is inverted: **any** negation/prohibition in
        the directive means "not an unconditional instruction", regardless of
        where the verb sits.

        Deliberately asymmetric: a false positive asks the human once, a false
        negative advances a project nobody asked to advance.
        """
        directive = cls._directive_part(message)
        lowered = directive.lower()
        if any(word in lowered for word in cls._NEGATIONS):
            return True
        # Structural fallback: "禁止推进" / "暂缓推进" / "请勿继续推进" — a
        # prohibition stem sitting immediately before the submit verb.  This is
        # what keeps the check from being a race between us and the vocabulary.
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
        """True when the *directive* is gated on something that has not happened."""
        lowered = cls._directive_part(message).lower()
        return any(word in lowered for word in cls._CONDITIONAL)

    @classmethod
    def is_imperative_submission(cls, message: str) -> bool:
        """Deterministic second opinion for a *model-proposed* ``submit_goal``.

        Returns True only when the sentence is unambiguously an instruction to
        do work: it names a submit verb, is not a question, not a quoted term,
        not negated and not conditional.  Anything else is staged for human
        confirmation rather than applied, so neither a model that over-eagerly
        reads a question as a request, nor a sentence with an ambiguous
        negation, can create work on its own.
        """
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
    def _read_for_question(cls, message: str, *, project_id: str | None,
                           task_id: str | None,
                           mentions_verb: bool) -> dict[str, Any]:
        """The read-only answer a question deserves."""
        lowered = message.lower()
        if task_id:
            return cls._intent("task_status", project_id=project_id,
                               task_id=task_id, reason="question about a task id")
        if any(word in lowered for word in cls._BLOCKERS) and project_id:
            return cls._intent("explain_blockers", project_id=project_id,
                               reason="question: blockers")
        if any(word in lowered for word in cls._KNOWLEDGE) and project_id:
            return cls._intent(
                "knowledge_query", project_id=project_id,
                reason="question: knowledge",
                parameters={"keywords": message})
        if not project_id:
            # "现在有哪些项目？" asks for the registry itself; anything else
            # without a resolvable project cannot be answered truthfully, so it
            # asks instead of guessing one.
            if any(word in lowered for word in cls._LIST_PROJECTS):
                return cls._intent("list_projects",
                                   reason="question: which projects exist")
            return cls._intent(
                "clarify", reason="question without a project",
                parameters={"question": "Which project should I look at? Add "
                                        "its name or id and I will read its state."})
        if any(word in lowered for word in cls._GOAL) or mentions_verb:
            return cls._intent("goal_status", project_id=project_id,
                               reason="question about goal progress")
        return cls._intent("project_status", project_id=project_id,
                           reason="question about project status")

    @classmethod
    def is_portfolio_request(cls, message: str) -> bool:
        """True when the sentence asks about several projects at once.

        Deliberately requires either a strong aggregation word or a weak one
        *plus* a second signal: "现在有哪些项目" is a registry question, while
        "所有项目有哪些未完成目标" is a portfolio question.  Treating the former
        as a portfolio request would replace a two-line list with a full report.
        """
        lowered = (message or "").lower()
        if any(word in lowered for word in cls._PORTFOLIO_STRONG):
            return True
        return (any(word in lowered for word in cls._PORTFOLIO_WEAK)
                and any(word in lowered for word in cls._PORTFOLIO_SECOND))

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
    def _intent(kind: str, *, reason: str, project_id=None, task_id=None,
                goal_id=None, parameters=None) -> dict[str, Any]:
        return {"intent": kind, "project_id": project_id, "task_id": task_id,
                "goal_id": goal_id, "reason": reason,
                "parameters": dict(parameters or {})}

    @staticmethod
    def _routed_project(message: str, projects: list[dict],
                        conversation: Mapping[str, Any]) -> str | None:
        """The project of this turn, as *already decided* by ``LDChat``.

        The router must not re-derive it: the routing decision is where the
        "do not guess" rules live (ambiguity, references, first-in-list).  It
        falls back to a name match only for callers that construct the payload
        themselves (the CLI/tests), where no routing is attached.
        """
        routing = conversation.get("project_routing") or {}
        if routing:
            return routing.get("project_id")
        return (HeuristicIntentRouter._match_project(message, projects)
                or conversation.get("selected_project_id"))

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
        """The owner's objective, not the whole instruction sentence.

        "继续推进 t50 项目：把包测试补齐" -> "把包测试补齐".  A goal's identity is
        derived from this text, so a polite prefix must not create a second goal
        for the same work.
        """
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
