"""Conversational LDChat service composed from ingress mixins."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from ld.chat_intent import (
    PORTFOLIO_INTENTS,
    READ_INTENTS,
    WRITE_INTENTS,
    ChatIntent,
    ChatIntentKind,
    ChatPolicyError,
    ChatValidationError,
    chat_intent_schema,
    parse_intent,
)
from ld.chat_store import LDChatStore

from .confirmation import _ConfirmationMixin
from .constants import (
    _PROJECT_BOUND_WRITES,
    _SECURITY_DOMAINS,
    CONVERSATION_WINDOW,
    ProjectRouting,
    _intent_from_dict,
    _is_portfolio_answer,
    _looks_like_local_content,
    _safe_history,
)
from .handlers import _ChatHandlersMixin
from .heuristic_router import HeuristicIntentRouter
from .portfolio import _PortfolioMixin
from .project_router import _ProjectRoutingMixin


class LDChat(
    _ProjectRoutingMixin,
    _PortfolioMixin,
    _ChatHandlersMixin,
    _ConfirmationMixin,
):
    """One conversational turn at a time, over the existing deterministic core."""

    def __init__(
        self,
        tools,
        goal_store,
        chat_store: LDChatStore,
        intent_model: Any | None = None,
        *,
        model_authorized_security_domains: tuple[str, ...] = (),
        fault_hook: Callable[[str], None] | None = None,
    ):
        unknown = set(model_authorized_security_domains) - _SECURITY_DOMAINS
        if unknown:
            raise ValueError(
                "unknown model security domains: " + ", ".join(sorted(unknown)))
        # Chat already owns the durable Goal store.  Bind it to the restricted
        # tool facade so task/goal questions can use the same read-only
        # relational recall path as model-driven ``inspect`` decisions.
        self._tools = (tools.with_goal_store(goal_store)
                       if hasattr(tools, "with_goal_store") else tools)
        self._goals = goal_store
        self._chats = chat_store
        self._model = intent_model
        self._domains = tuple(sorted(set(model_authorized_security_domains)))
        self._fault_hook = fault_hook

    # ------------------------------------------------------------------ #
    # public turn entry point
    # ------------------------------------------------------------------ #
    def handle(self, message: str, *, conversation_id: str | None = None,
               project_id: str | None = None) -> dict[str, Any]:
        """Process one user message and return the rendered turn.

        ``project_id`` has two distinct meanings, decided by whether the
        conversation already exists:

        * **creating** a conversation — it is the conversation's project binding
          (the historical UI-1 behaviour: ``ld chat --project`` and the console
          resume entry point both bind);
        * an **existing global conversation** — it is the project selected for
          *this turn only*.  A global conversation is never rebound by a turn,
          so discussing project B after project A keeps one conversation id.
        """
        if not isinstance(message, str) or not message.strip():
            raise ValueError("message must be a non-empty string")
        conversation = self._chats.ensure_conversation(
            conversation_id, project_id=project_id)
        conversation_id = conversation["conversation_id"]
        bound = conversation.get("project_id")
        if bound:
            # A project-bound conversation is the isolation boundary: it may not
            # be switched by a request field or by a sentence.  Callers that need
            # a cross-project discussion must start a global conversation.
            if project_id is not None and project_id != bound:
                raise ChatPolicyError(
                    "this conversation is bound to project "
                    f"{bound} and cannot be switched to another project")
            other = self._foreign_project_in(message, bound)
            if other:
                # The sentence points at another project's data.  Answering it
                # about this conversation's project would be worse than
                # refusing: it looks like a correct answer to the question the
                # human asked.  A cross-project discussion needs a global
                # conversation, which is one click away and adds no capability.
                raise ChatPolicyError(
                    f"this conversation is bound to project {bound}; it cannot "
                    f"discuss project {other}. Start a new (global) conversation.")
            routing = ProjectRouting(bound, "bound")
        else:
            routing = self._route_project(message, conversation_id, project_id)

        self._chats.append_message(conversation_id, role="user",
                                   content=message.strip())

        pending = conversation.get("pending_action")
        if pending:
            return self._handle_confirmation(
                conversation_id, message, pending, routing=routing,
                requested_project=project_id)

        intent, intent_meta = self._classify(message, conversation_id, routing)
        turn = self._dispatch(intent, conversation, message,
                              intent_source=intent_meta, routing=routing)
        # The turn may have been *re-mapped* (a write refused for lack of a
        # single project becomes a clarification).  The transcript and the audit
        # log must record what actually happened, not what was classified:
        # storing the original ``submit_goal`` while answering "I did not create
        # anything" makes the history say work was requested and accepted.
        effective = turn.get("intent")
        intent = _intent_from_dict(effective) if effective else intent
        turn = {key: value for key, value in turn.items() if key != "intent"}
        self._record_turn(conversation_id, intent, turn)
        return {"conversation_id": conversation_id, "intent": intent.to_dict(),
                "intent_source": intent_meta,
                "project_routing": routing._asdict(), **turn}



    def _classify(self, message: str, conversation_id: str,
                  routing: ProjectRouting) -> tuple[ChatIntent, str]:
        projects = self._safe("list_projects", self._tools.list_projects, [])
        project_id = routing.project_id
        project_rows = [
            {"project_id": item.get("project_id"),
             "active": item.get("active"),
             "context_version": item.get("context_version"),
             "task_count": item.get("task_count"),
             "verified": item.get("verified"),
             "rejected": item.get("rejected"),
             **({"name": item.get("name")} if "local" in self._domains else {})}
            for item in projects]

        conversation = self._chats.get_conversation(conversation_id) or {}
        goals = []
        if project_id:
            goals = [{"goal_id": goal.get("goal_id"),
                      "status": goal.get("status"),
                      "task_count": goal.get("task_count")}
                     for goal in self._goals.find_by_project(project_id)]
        selected_goal = None
        if goals:
            live = [goal for goal in goals
                    if goal.get("status") in ("active", "waiting", "needs_human")]
            selected_goal = (live or goals)[0]["goal_id"]

        # The current message is *also* model input, and the history projection
        # said nothing about it (M4-D re-audit P0).  "DNF 里那个本地密钥是 XXX,
        # 为什么这样设计?" forwarded the secret verbatim to an endpoint that was
        # never authorized for ``local``.
        #
        # Policy is authorization-based, NOT detection-based (second re-audit
        # P0-1).  Detection cannot establish that a sentence is safe: "t53 的
        # 客户内部代号是蓝鲸七号" is internal information and matches no marker,
        # so "withhold only when a keyword fires" is equivalent to "send
        # everything that does not look like a password".  So:
        #
        #   * model authorized for ``local``  -> the message may be sent (plus an
        #     extra tripwire, which only ever withholds more);
        #   * model not authorized for local  -> the raw message is NOT sent,
        #     regardless of what it looks like.  The turn is answered by the
        #     in-process router, which needs no endpoint.  Sharing raw text with
        #     such a model requires deliberately granting ``local``, i.e. an
        #     explicit decision by the operator rather than a guess.
        #
        # We do not redact instead of withholding: a mangled question gets a
        # confidently wrong answer, and the operator cannot tell that nothing
        # left the machine.
        local_authorized = "local" in self._domains
        withheld = (not local_authorized) or _looks_like_local_content(message)
        withhold_reason = (
            "model_not_authorized_for_local" if not local_authorized
            else "local_content_markers")
        known_task_ids = self._recent_task_ids(project_id)
        chat_input = {
            "schema_version": "m4-d.v1",
            "message": ("" if withheld else message),
            "conversation": {
                "conversation_id": conversation_id,
                "selected_project_id": project_id,
                "selected_goal_id": selected_goal,
                # How the project of *this turn* was determined.  Told to the
                # classifier so it does not have to guess, and so a model that
                # sees an ambiguous sentence is expected to ask rather than
                # pick one of the candidates.
                "project_routing": {
                    "source": routing.source,
                    "project_id": routing.project_id,
                    "candidates": list(routing.candidates),
                },
                "conversation_is_global": self._is_global(conversation_id),
                # Security projection, not the raw transcript: the LD's own
                # answers may quote project knowledge, and this payload goes to
                # the classifier endpoint (M4-D audit P0-2).
                "recent_turns": _safe_history(
                    self._chats.recent_turns(
                        conversation_id, limit=CONVERSATION_WINDOW),
                    domains=self._domains),
            },
            "projects": project_rows,
            "goals": goals,
            "known_task_ids": known_task_ids,
            "security": {
                "authorized_context_domains": list(self._domains),
                "project_names_included": "local" in self._domains,
                "message_withheld": withheld,
                "message_withheld_reason": withhold_reason if withheld else None,
                "note": ("Project roots, Effective Prompts, task text, the LD's "
                         "own answer text and unapproved security domains are "
                         "excluded. recent_turns carries the owner's words plus "
                         "intent labels and ids only. message_withheld=true means "
                         "the current message was not sent at all: either this "
                         "model is not authorized for local-domain content "
                         "(the default), or an extra tripwire matched obvious "
                         "credentials in it."),
            },
            "rules": [
                "Return exactly one structured intent; never return code or commands.",
                "You cannot approve, deny, write project knowledge, or dispatch work.",
                "Use submit_goal only when the owner clearly asks to advance a project.",
                "Use resume_goal only for a goal in needs_human; the human confirms it.",
                "Use clarify when the request is ambiguous or names no project.",
                ("When project_routing.source is 'ambiguous', or is 'none' and the "
                 "owner wants work started, return clarify naming the candidate "
                 "projects: never pick one because it appeared first or was "
                 "discussed before."),
                ("A project named only by 'this project' is resolved from "
                 "conversation.project_routing; do not substitute a different "
                 "project."),
            ],
            "intent_schema": chat_intent_schema(),
        }
        if self._model is None or withheld:
            # The router runs in-process: it may see the real sentence even when
            # the model may not, because nothing leaves this machine.
            local_input = dict(chat_input, message=message)
            raw = HeuristicIntentRouter().classify(local_input)
            return (parse_intent(raw),
                    "local_only" if withheld else "heuristic_router")

        # A cross-project read is decided by the ledger-shaped router, not by an
        # intent model.  The deployed classifier could not produce a valid
        # ``parameters.focus`` for ``portfolio_status``, which turned a purely
        # deterministic question into "clarify" and made the console's global
        # overview unreachable.  This is a pre-route on the *message*: invalid,
        # unavailable or inexact model answers still fail closed for every
        # other intent, and are never silently replaced by a router guess.
        if self._is_deterministic_portfolio_read(message, routing):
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
                    pass  # fall through; the fast path is never widened
        try:
            raw = (self._model.classify(chat_input)
                   if hasattr(self._model, "classify") else self._model(chat_input))
        except Exception as exc:  # noqa: BLE001 - transport boundary
            return (ChatIntent(ChatIntentKind.CLARIFY, None, None, None,
                               f"intent classifier failed: {type(exc).__name__}",
                               {"question": "I could not reach the LD model. "
                                            "Please retry, or ask for a project "
                                            "status by name."}),
                    "model_unavailable")
        try:
            return parse_intent(raw), "model"
        except ChatPolicyError:
            raise
        except ChatValidationError as exc:
            return (ChatIntent(ChatIntentKind.CLARIFY, None, None, None,
                               f"intent rejected: {exc}",
                               {"question": "I did not understand that as a "
                                            "project-management request. Which "
                                            "project should I look at?"}),
                    "invalid_model_intent")

    # ------------------------------------------------------------------ #
    # dispatch
    # ------------------------------------------------------------------ #
    def _dispatch(self, intent: ChatIntent, conversation: dict,
                  message: str, *, intent_source: str = "heuristic_router",
                  routing: ProjectRouting | None = None,
                  confirmed_stage: bool = False) -> dict[str, Any]:
        handlers = {
            ChatIntentKind.LIST_PROJECTS: self._list_projects,
            ChatIntentKind.PORTFOLIO_STATUS: self._portfolio_status,
            ChatIntentKind.PROJECT_STATUS: self._project_status,
            ChatIntentKind.EXPLAIN_BLOCKERS: self._explain_blockers,
            ChatIntentKind.GOAL_STATUS: self._goal_status,
            ChatIntentKind.TASK_STATUS: self._task_status,
            ChatIntentKind.KNOWLEDGE_QUERY: self._knowledge_query,
            ChatIntentKind.SUBMIT_GOAL: self._submit_goal,
            ChatIntentKind.RESUME_GOAL: self._resume_goal,
            ChatIntentKind.CLARIFY: self._clarify,
        }
        handler = handlers[intent.intent]
        staged = False
        if routing is None:
            routing = ProjectRouting(intent.project_id, "named")
        if routing.source == "bound" and intent.project_id and \
                intent.project_id != routing.project_id:
            # A bound conversation is the project-isolation boundary.  A sentence
            # naming another project does not get to move it, not even for a
            # read: that would answer project B's question in project A's
            # conversation and, worse, could later be confirmed as A's write.
            raise ChatPolicyError(
                f"this conversation is bound to project {routing.project_id}; "
                f"it cannot read or write project {intent.project_id}. Start a "
                "global conversation to discuss several projects.")
        if intent.intent in _PROJECT_BOUND_WRITES:
            # A write must name *one* project.  The routing decision is the only
            # authority; a missing/ambiguous one becomes a clarification here,
            # before any handler can create a Goal.
            project_id, question = self._write_project(intent, routing, message)
            if question is not None:
                return {"answer": question,
                        # The turn *is* a clarification: reporting the classifier's
                        # original write intent would claim work was requested
                        # when nothing was accepted.
                        "intent": ChatIntent(
                            ChatIntentKind.CLARIFY, None, None, None,
                            "write without a single resolved project",
                            {"question": question}).to_dict(),
                        "facts": {"clarify": True,
                                  "routing": routing._asdict(),
                                  "candidates": list(routing.candidates)},
                        "goal_ids": [], "pending_action": None,
                        "requires_confirmation": False,
                        "staged_for_confirmation": False,
                        "project_routing": routing._asdict()}
            intent = replace(intent, project_id=project_id)
        elif (routing.source == "ambiguous"
                and intent.intent is not ChatIntentKind.CLARIFY
                and not _is_portfolio_answer(intent.intent, message)):
            # A read also cannot be answered when the sentence points at several
            # projects: any single-project answer would be about a project the
            # human may not have meant.  Two kinds of answer are exempt because
            # they are not about one project at all: a genuine registry question,
            # and a portfolio report (whose subject *is* every project).  The
            # registry exemption stays conditional on the wording — an ambiguous
            # sentence that merely got classified as ``list_projects`` must still
            # be refused, or ambiguity would silently become a project list.
            answer = (
                "这一句可能指向多个项目："
                f"{', '.join(routing.candidates)}。我没有读取或创建任何东西。"
                "请指明项目名称或 ID。")
            return {"answer": answer,
                    # The turn *is* a clarification, whatever the classifier
                    # labelled it: saying "list_projects" while answering with a
                    # question would misreport what happened.
                    "intent": ChatIntent(
                        ChatIntentKind.CLARIFY, None, None, None,
                        "ambiguous project for this turn",
                        {"question": answer}).to_dict(),
                    "facts": {"clarify": True,
                              "routing": routing._asdict(),
                              "candidates": list(routing.candidates)},
                    "goal_ids": [], "pending_action": None,
                    "requires_confirmation": False,
                    "staged_for_confirmation": False,
                    "project_routing": routing._asdict()}
        elif routing.project_id and intent.project_id and intent.intent not in (
                ChatIntentKind.LIST_PROJECTS,):
            # A read is refused when the model asks about a different project
            # than the sentence deterministically points at.  Answering it would
            # render one project's state under another project's question.
            resolved = self._resolve_project(routing.project_id)
            if resolved and self._resolve_project(intent.project_id) != resolved:
                raise ChatPolicyError(
                    f"this turn is deterministically about project {resolved}; "
                    f"it cannot read project {intent.project_id}. Naming the "
                    "project you mean is required.")
        if intent.intent is ChatIntentKind.SUBMIT_GOAL and not confirmed_stage:
            bound_project = conversation.get("project_id")
            # A **global** conversation always stages: the operator talks about
            # many projects there, so creating a goal is a project-level write
            # that must be read back (name, id, full objective, goal id) and
            # confirmed.  Even a sentence the deterministic router reads as an
            # unambiguous instruction does not skip that step — the routing
            # proves *which project*, not that the human meant to start work.
            #
            # A **project-bound** conversation keeps the historical behaviour:
            # only a model-proposed submit that the deterministic second opinion
            # does not read as an instruction is staged.
            must_stage = bound_project is None or (
                intent_source == "model"
                and not HeuristicIntentRouter.is_imperative_submission(message))
            if must_stage:
                staged = True
                answer, facts, goal_ids, pending = self._submit_goal(
                    intent, conversation, message, staged=True)
            else:
                answer, facts, goal_ids, pending = handler(
                    intent, conversation, message)
        else:
            answer, facts, goal_ids, pending = handler(intent, conversation, message)
        return {"answer": answer, "facts": facts, "goal_ids": goal_ids,
                "pending_action": pending,
                "requires_confirmation": bool(pending),
                "staged_for_confirmation": staged,
                "project_routing": routing._asdict()}
