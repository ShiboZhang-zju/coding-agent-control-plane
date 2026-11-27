"""Conversational entry point for the single global LD (M4-D) — thin coordinator facade.

Decomposed in Phase 4A into cohesive submodules:
- :mod:`ld.chat_routing`      — intent classification, project routing, outbound safety
- :mod:`ld.chat_confirmation` — staged write confirmation state machine
- :mod:`ld.portfolio`         — cross-project ledger aggregation & rule judgement
- :mod:`ld.chat_render`       — deterministic text rendering

All historical public symbols remain re-exported here for backward compatibility.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from ld.chat_confirmation import (
    MAX_GOAL_CHARS,
    _stop_signature,
    build_staged_resume_pending,
    build_staged_submit_pending,
    handle_confirmation,
)
from ld.chat_intent import (
    ChatIntent,
    ChatIntentKind,
    ChatPolicyError,
    ChatValidationError,
    chat_intent_schema,
    parse_intent,
)
from ld.chat_render import (
    render_explain_blockers,
    render_goal_status,
    render_knowledge_query,
    render_list_projects,
    render_portfolio_status,
    render_project_status,
    render_staged_resume_goal,
    render_staged_submit_goal,
    render_submit_goal_created,
    render_task_status,
)
from ld.chat_routing import (
    CONVERSATION_WINDOW,
    HISTORY_CHARS,
    HeuristicIntentRouter,
    IntentModel,
    ProjectRouting,
    _PROJECT_BOUND_WRITES,
    _SECURITY_DOMAINS,
    _has_project_reference,
    _intent_from_dict,
    _is_portfolio_answer,
    _is_registry_question,
    _looks_like_local_content,
    _safe_history,
    _tokens,
    classify_turn,
    foreign_project_in_message,
    is_deterministic_portfolio_read,
    match_projects,
    resolve_write_project,
    route_project_turn,
    routing_of_turn,
)
from ld.chat_store import LDChatStore
from ld.goal_store import goal_identity
from ld.portfolio import (
    ABNORMAL_VERDICTS,
    BUDGET_STOP_MARKERS,
    KNOWN_STOP_REASONS,
    MAX_REPORTED_WORK_ITEMS,
    TERMINAL_GOAL_STATUSES,
    _is_budget_stop,
    _is_known_stop_reason,
    aggregate_portfolio_facts,
    build_portfolio_response_facts,
    collect_attention_items,
    collect_goal_rows,
    collect_project_metrics,
    judge_portfolio,
)


class LDChat:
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
                "unknown model security domains: " + ", ".join(sorted(unknown))
            )
        self._tools = (
            tools.with_goal_store(goal_store)
            if hasattr(tools, "with_goal_store") else tools
        )
        self._goals = goal_store
        self._chats = chat_store
        self._model = intent_model
        self._domains = tuple(sorted(set(model_authorized_security_domains)))
        self._fault_hook = fault_hook

    # ------------------------------------------------------------------ #
    # public turn entry point
    # ------------------------------------------------------------------ #
    def handle(
        self, message: str, *, conversation_id: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(message, str) or not message.strip():
            raise ValueError("message must be a non-empty string")
        conversation = self._chats.ensure_conversation(
            conversation_id, project_id=project_id
        )
        conversation_id = conversation["conversation_id"]
        bound = conversation.get("project_id")
        if bound:
            if project_id is not None and project_id != bound:
                raise ChatPolicyError(
                    "this conversation is bound to project "
                    f"{bound} and cannot be switched to another project"
                )
            other = self._foreign_project_in(message, bound)
            if other:
                raise ChatPolicyError(
                    f"this conversation is bound to project {bound}; it cannot "
                    f"discuss project {other}. Start a new (global) conversation."
                )
            routing = ProjectRouting(bound, "bound")
        else:
            routing = self._route_project(message, conversation_id, project_id)

        self._chats.append_message(
            conversation_id, role="user", content=message.strip()
        )

        pending = conversation.get("pending_action")
        if pending:
            return handle_confirmation(
                conversation_id=conversation_id,
                message=message,
                pending=pending,
                routing=routing,
                requested_project=project_id,
                chats=self._chats,
                goals=self._goals,
                resolve_project=self._resolve_project,
                require_project=self._require_project,
                classify_fn=self._classify,
                dispatch_fn=self._dispatch,
                record_turn=self._record_turn,
            )

        intent, intent_meta = self._classify(message, conversation_id, routing)
        turn = self._dispatch(
            intent, conversation, message,
            intent_source=intent_meta, routing=routing,
        )
        effective = turn.get("intent")
        intent = _intent_from_dict(effective) if effective else intent
        turn = {key: value for key, value in turn.items() if key != "intent"}
        self._record_turn(conversation_id, intent, turn)
        return {
            "conversation_id": conversation_id,
            "intent": intent.to_dict(),
            "intent_source": intent_meta,
            "project_routing": routing._asdict(),
            **turn,
        }

    # ------------------------------------------------------------------ #
    # project routing
    # ------------------------------------------------------------------ #
    def _route_project(
        self, message: str, conversation_id: str, explicit: str | None
    ) -> ProjectRouting:
        return route_project_turn(
            message=message,
            explicit_project_id=self._resolve_project(explicit) if explicit else None,
            projects=self._safe("list_projects", self._tools.list_projects, []),
            task_rows=self._safe("recent_tasks_all", self._all_task_rows, []),
            goal_rows=self._safe("all_goals", self._goals.all_goals, []),
            recent_turns=self._chats.recent_turns(
                conversation_id, limit=CONVERSATION_WINDOW * 2
            ),
        )

    def _foreign_project_in(self, message: str, bound: str) -> str | None:
        return foreign_project_in_message(
            message=message,
            bound=bound,
            projects=self._safe("list_projects", self._tools.list_projects, []),
            task_rows=self._safe("recent_tasks_all", self._all_task_rows, []),
            goal_rows=self._safe("all_goals", self._goals.all_goals, []),
        )

    def _all_task_rows(self) -> list[dict]:
        return list(self._tools.service.store.all())

    def _is_global(self, conversation_id: str) -> bool:
        conversation = self._chats.get_conversation(conversation_id) or {}
        return not conversation.get("project_id")

    def _write_project(
        self, intent: ChatIntent, routing: ProjectRouting, message: str
    ) -> tuple[str | None, str | None]:
        return resolve_write_project(
            intent, routing, message,
            projects=self._safe("list_projects", self._tools.list_projects, []),
            resolve_project=self._resolve_project,
            require_project=self._require_project,
        )

    # ------------------------------------------------------------------ #
    # classification & dispatch
    # ------------------------------------------------------------------ #
    def _classify(
        self, message: str, conversation_id: str, routing: ProjectRouting
    ) -> tuple[ChatIntent, str]:
        projects = self._safe("list_projects", self._tools.list_projects, [])
        project_id = routing.project_id
        goals = (
            [
                {
                    "goal_id": goal.get("goal_id"),
                    "status": goal.get("status"),
                    "task_count": goal.get("task_count"),
                }
                for goal in self._goals.find_by_project(project_id)
            ]
            if project_id else []
        )
        return classify_turn(
            message=message,
            conversation_id=conversation_id,
            routing=routing,
            projects=projects,
            goals=goals,
            known_task_ids=self._recent_task_ids(project_id),
            recent_turns=self._chats.recent_turns(
                conversation_id, limit=CONVERSATION_WINDOW
            ),
            conversation_is_global=self._is_global(conversation_id),
            domains=self._domains,
            model=self._model,
        )

    def _dispatch(
        self, intent: ChatIntent, conversation: dict, message: str, *,
        intent_source: str = "heuristic_router",
        routing: ProjectRouting | None = None,
        confirmed_stage: bool = False,
    ) -> dict[str, Any]:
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
        if routing.source == "bound" and intent.project_id and intent.project_id != routing.project_id:
            raise ChatPolicyError(
                f"this conversation is bound to project {routing.project_id}; "
                f"it cannot read or write project {intent.project_id}. Start a "
                "global conversation to discuss several projects."
            )
        if intent.intent in _PROJECT_BOUND_WRITES:
            project_id, question = self._write_project(intent, routing, message)
            if question is not None:
                return {
                    "answer": question,
                    "intent": ChatIntent(
                        ChatIntentKind.CLARIFY, None, None, None,
                        "write without a single resolved project",
                        {"question": question},
                    ).to_dict(),
                    "facts": {
                        "clarify": True,
                        "routing": routing._asdict(),
                        "candidates": list(routing.candidates),
                    },
                    "goal_ids": [], "pending_action": None,
                    "requires_confirmation": False,
                    "staged_for_confirmation": False,
                    "project_routing": routing._asdict(),
                }
            intent = replace(intent, project_id=project_id)
        elif (routing.source == "ambiguous"
                and intent.intent is not ChatIntentKind.CLARIFY
                and not _is_portfolio_answer(intent.intent, message)):
            answer = (
                "这一句可能指向多个项目："
                f"{', '.join(routing.candidates)}。我没有读取或创建任何东西。"
                "请指明项目名称或 ID。"
            )
            return {
                "answer": answer,
                "intent": ChatIntent(
                    ChatIntentKind.CLARIFY, None, None, None,
                    "ambiguous project for this turn",
                    {"question": answer},
                ).to_dict(),
                "facts": {
                    "clarify": True,
                    "routing": routing._asdict(),
                    "candidates": list(routing.candidates),
                },
                "goal_ids": [], "pending_action": None,
                "requires_confirmation": False,
                "staged_for_confirmation": False,
                "project_routing": routing._asdict(),
            }
        elif routing.project_id and intent.project_id and intent.intent not in (
            ChatIntentKind.LIST_PROJECTS,
        ):
            resolved = self._resolve_project(routing.project_id)
            if resolved and self._resolve_project(intent.project_id) != resolved:
                raise ChatPolicyError(
                    f"this turn is deterministically about project {resolved}; "
                    f"it cannot read project {intent.project_id}. Naming the "
                    "project you mean is required."
                )

        if intent.intent is ChatIntentKind.SUBMIT_GOAL and not confirmed_stage:
            bound_project = conversation.get("project_id")
            must_stage = bound_project is None or (
                intent_source == "model"
                and not HeuristicIntentRouter.is_imperative_submission(message)
            )
            if must_stage:
                staged = True
                answer, facts, goal_ids, pending = self._submit_goal(
                    intent, conversation, message, staged=True
                )
            else:
                answer, facts, goal_ids, pending = handler(
                    intent, conversation, message
                )
        else:
            answer, facts, goal_ids, pending = handler(intent, conversation, message)
        return {
            "answer": answer, "facts": facts, "goal_ids": goal_ids,
            "pending_action": pending,
            "requires_confirmation": bool(pending),
            "staged_for_confirmation": staged,
            "project_routing": routing._asdict(),
        }

    # ------------------------------------------------------------------ #
    # read handlers
    # ------------------------------------------------------------------ #
    def _list_projects(self, intent, conversation, message):
        projects = self._tools.list_projects()
        if not projects:
            return (
                "No projects are registered yet. Add one with "
                "`controlplane project add <name> <root>`."
            ), {"projects": []}, [], None
        pairs = [(item, self._project_metrics(item["project_id"])) for item in projects]
        answer, rows = render_list_projects(pairs)
        return answer, {"projects": rows}, [], None

    def _portfolio_status(self, intent, conversation, message):
        projects = self._tools.list_projects()
        if not projects:
            return (
                "No projects are registered yet, so there is nothing to "
                "summarise. Add one with `controlplane project add <name> <root>`."
            ), {"projects": [], "portfolio": True}, [], None
        portfolio = [
            {"project": item, "metrics": self._project_metrics(item["project_id"])}
            for item in projects
        ]
        agg = aggregate_portfolio_facts(portfolio)
        priorities = judge_portfolio(portfolio)
        answer = render_portfolio_status(
            portfolio, agg["totals"], agg["unknowns"], priorities
        )
        return answer, build_portfolio_response_facts(portfolio, agg, priorities), [], None

    def _project_status(self, intent, conversation, message):
        project_id = intent.project_id
        progress = self._tools.get_project_progress(project_id)
        brief = self._tools.get_project_brief(project_id)
        goals = self._goal_rows(project_id, include_completed=True)
        blocked = self._attention_items(progress)
        answer = render_project_status(
            project_id=project_id, progress=progress, goals=goals, blocked=blocked
        )
        return answer, {
            "project_id": project_id,
            "counts": progress.get("counts") or {},
            "blocked": blocked,
            "goals": goals,
            "context_version": progress.get("context_version"),
            "entry_count": brief.get("entry_count"),
            "verified_context": brief.get("verified_count"),
        }, [goal["goal_id"] for goal in goals], None

    def _explain_blockers(self, intent, conversation, message):
        project_id = intent.project_id
        progress = self._tools.get_project_progress(project_id)
        blocked = self._attention_items(progress)
        goals = self._goal_rows(project_id)
        details = [
            (
                task,
                self._safe(
                    "get_task_status",
                    lambda tid=task["task_id"]: self._tools.get_task_status(tid),
                    {},
                ),
            )
            for task in blocked
        ]
        parked = [goal for goal in goals if goal["status"] == "needs_human"]
        answer = render_explain_blockers(
            project_id=project_id,
            project_name=progress.get("name"),
            blocked_details=details,
            parked_goals=parked,
        )
        return answer, {
            "project_id": project_id, "blocked": blocked,
            "needs_human_goals": parked,
        }, [g["goal_id"] for g in parked], None

    def _goal_status(self, intent, conversation, message):
        project_id = intent.project_id
        goals = self._goal_rows(
            project_id,
            include_completed=bool(intent.parameters.get("include_completed", True)),
        )
        if not goals:
            return (
                f"Project {project_id} has no goals yet.",
                {"project_id": project_id, "goals": []}, [], None,
            )
        answer = render_goal_status(project_id=project_id, goals=goals)
        return answer, {"project_id": project_id, "goals": goals}, [
            goal["goal_id"] for goal in goals
        ], None

    def _task_status(self, intent, conversation, message):
        status = self._tools.get_task_status(intent.task_id)
        if intent.project_id and status.get("project_id") != intent.project_id:
            raise ChatPolicyError(
                f"task {intent.task_id} does not belong to project {intent.project_id}"
            )
        recall = self._safe(
            "get_recall_summary",
            lambda: self._tools.get_recall_summary(
                status.get("project_id"), object_type="task",
                object_id=status["task_id"], limit=50, char_budget=1_500,
            ),
            None,
        )
        recall_refs = ((recall or {}).get("object") or {}).get("refs") or []
        answer = render_task_status(
            status=status, recall=recall, recall_refs=recall_refs
        )
        return answer, {
            "task": status,
            "recall_refs": recall_refs,
            "recall_schema_version": (recall or {}).get("schema_version"),
        }, [], None

    def _knowledge_query(self, intent, conversation, message):
        project_id = intent.project_id
        entries = self._tools.service.context.list_entries(
            project_id, kind=intent.parameters.get("kind")
        )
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
            return (
                f"No project knowledge in {project_id} matched that. "
                "Say what you want to record and I will stage it as a "
                "candidate entry for review."
            ), {"project_id": project_id, "entries": []}, [], None
        answer = render_knowledge_query(project_id=project_id, chosen=chosen)
        return answer, {
            "project_id": project_id,
            "context_version": self._tools.service.store.context_version(project_id),
            "entries": [
                {
                    "id": e["id"], "kind": e["kind"], "title": e["title"],
                    "verification": e["verification"], "version": e["version"],
                }
                for e in chosen
            ],
        }, [], None

    def _clarify(self, intent, conversation, message):
        question = intent.parameters.get("question") or "Which project should I look at?"
        return question, {"clarify": True}, [], None

    # ------------------------------------------------------------------ #
    # write handlers & structured console entry points
    # ------------------------------------------------------------------ #
    def _submit_goal(self, intent, conversation, message, *, staged: bool = False):
        project_id = self._require_project(intent.project_id)
        goal_text = intent.parameters["goal"].strip()
        if not goal_text:
            raise ChatValidationError("submit_goal needs a non-empty objective")
        if len(goal_text) > MAX_GOAL_CHARS:
            raise ChatValidationError(
                f"submit_goal objective is {len(goal_text)} characters; the limit "
                f"is {MAX_GOAL_CHARS}. Shorten it — a truncated objective would be "
                "a different goal than the one you confirm."
            )
        goal_id, goal_ref = goal_identity(goal_text, project_id)
        existing = self._goals.get(goal_id) or {}
        if staged:
            pending = build_staged_submit_pending(
                project_id=project_id, goal_id=goal_id,
                goal_ref=goal_ref, goal_text=goal_text, reason=intent.reason,
            )
            answer = render_staged_submit_goal(
                project_label=self._project_label(project_id),
                project_id=project_id, goal_text=goal_text, goal_id=goal_id,
            )
            return answer, {
                "project_id": project_id, "goal_id": goal_id,
                "goal_ref": goal_ref, "staged": True,
                "goal_chars": len(goal_text), "reused": bool(existing),
            }, [], pending

        goal = self._goals.get_or_create(goal_id, project_id, goal_text, goal_ref)
        others = [
            item for item in self._goals.find_by_project(project_id)
            if item.get("goal_id") != goal_id
            and item.get("status") in ("active", "waiting", "needs_human")
        ]
        answer = render_submit_goal_created(
            project_id=project_id, goal_id=goal_id, goal_text=goal_text,
            goal=goal, existing=existing, other_unfinished=others,
        )
        return answer, {
            "project_id": project_id, "goal_id": goal_id, "goal_ref": goal_ref,
            "status": goal.get("status"), "reused": bool(existing),
            "max_decisions": goal.get("max_decisions_total"),
            "max_tasks": goal.get("max_tasks_total"),
        }, [goal_id], None

    def publish_goal(self, *, project_id: str, objective: str) -> dict[str, Any]:
        """Create or reuse the Goal for one explicitly submitted objective."""
        owned_project = self._require_project(project_id)
        if not isinstance(objective, str):
            raise ChatValidationError("objective must be a string")
        goal_text = objective.strip()
        if not goal_text:
            raise ChatValidationError("objective must be a non-empty string")
        if len(goal_text) > MAX_GOAL_CHARS:
            raise ChatValidationError(
                f"objective is {len(goal_text)} characters; the limit is "
                f"{MAX_GOAL_CHARS}. Shorten it — a truncated objective would be a "
                "different goal than the one you submitted."
            )
        goal_id, goal_ref = goal_identity(goal_text, owned_project)
        existing = self._goals.get(goal_id) or {}
        goal = existing or self._goals.get_or_create(
            goal_id, owned_project, goal_text, goal_ref
        )
        status = goal.get("status")
        next_step = (
            "goal_is_terminal"
            if status in ("completed", "failed", "needs_human")
            else "waiting_for_ld_runner"
        )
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
            "forwarding_chain": [
                "console -> LDChat.submit_goal (this call)",
                "LDGoalRunner wakes the LD when the observed state changes",
                "LD -> LDTools.submit_project_task -> ControlPlane",
                "Runtime dispatches the WorkItem to the Worker",
                "Ledger verdict is the only acceptance truth",
            ],
        }

    def stage_resume_goal(self, *, project_id: str, goal_id: str) -> dict[str, Any]:
        """Stage a resume for one explicitly named goal (console entry point)."""
        owned_project = self._require_project(project_id)
        goal = self._goals.get(goal_id) or {}
        if not goal:
            raise ChatPolicyError(f"no goal {goal_id}")
        if goal.get("project_id") != owned_project:
            raise ChatPolicyError(
                f"goal {goal_id} belongs to project {goal.get('project_id')}, "
                f"not {owned_project}"
            )
        conversation = self._chats.create_conversation(project_id=owned_project)
        conversation_id = conversation["conversation_id"]
        self._chats.append_message(
            conversation_id, role="user",
            content=f"从 Dashboard 请求恢复 Goal {goal_id}（仅暂存，需二次确认）。",
        )
        intent = ChatIntent(
            ChatIntentKind.RESUME_GOAL, owned_project, None, goal_id,
            "console requested a resume of this specific goal", {},
        )
        answer, facts, goal_ids, pending = self._resume_goal(intent, conversation, "")
        turn = {
            "answer": answer, "facts": facts, "goal_ids": goal_ids,
            "pending_action": pending, "requires_confirmation": bool(pending),
            "staged_for_confirmation": bool(pending),
        }
        self._record_turn(conversation_id, intent, turn)
        return {
            "conversation_id": conversation_id,
            "intent": intent.to_dict(),
            "intent_source": "console_staged_resume",
            **turn,
        }

    def _resume_goal(self, intent, conversation, message):
        goal = self._goals.get(intent.goal_id) or {}
        if not goal:
            raise ChatPolicyError(f"no goal {intent.goal_id}")
        project_id = self._require_project(intent.project_id or goal.get("project_id"))
        if goal.get("project_id") != project_id:
            raise ChatPolicyError(
                f"goal {intent.goal_id} belongs to project "
                f"{goal.get('project_id')}, not {project_id}"
            )
        if goal.get("status") != "needs_human":
            return (
                f"Goal {intent.goal_id} is {goal.get('status')}, not "
                "needs_human; there is nothing to resume."
            ), {"goal_id": intent.goal_id, "status": goal.get("status")}, [
                intent.goal_id
            ], None
        pending = build_staged_resume_pending(
            project_id=project_id, goal_id=intent.goal_id, goal=goal
        )
        answer = render_staged_resume_goal(
            project_label=self._project_label(project_id),
            project_id=project_id, goal_id=intent.goal_id, goal=goal,
        )
        return answer, {
            "goal_id": intent.goal_id,
            "status": goal.get("status"),
            "decision_count": pending["decision_count"],
            "staged": True,
        }, [intent.goal_id], pending

    # ------------------------------------------------------------------ #
    # shared helpers & portfolio delegations
    # ------------------------------------------------------------------ #
    def _record_turn(
        self, conversation_id: str, intent: ChatIntent,
        turn: dict[str, Any], *, role: str = "ld",
    ) -> None:
        facts = turn.get("facts")
        routing = turn.get("project_routing")
        if isinstance(routing, dict) and routing.get("source"):
            facts = dict(facts or {})
            facts["project_routing"] = routing
        self._chats.append_message(
            conversation_id, role=role, content=turn["answer"][:4000],
            intent=intent.to_dict(), facts=facts,
            goal_ids=turn.get("goal_ids") or [],
        )
        self._chats.set_pending_action(conversation_id, turn.get("pending_action"))
        if self._fault_hook is not None:
            self._fault_hook("after_chat_turn")

    def _project_metrics(self, project_id: str) -> dict:
        return collect_project_metrics(
            self._tools, self._goals, project_id, goal_rows_fn=self._goal_rows
        )

    def _attention_items(self, progress: dict) -> list[dict]:
        return collect_attention_items(progress, metrics_fn=self._project_metrics)

    def _goal_rows(self, project_id: str, *, include_completed: bool = True) -> list[dict]:
        return collect_goal_rows(
            self._tools, self._goals, project_id,
            include_completed=include_completed,
        )

    def _recent_task_ids(self, project_id: str | None) -> list[str]:
        if not project_id:
            return []
        try:
            return [
                task["task_id"]
                for task in self._tools.get_project_tasks(project_id, limit=20)
            ]
        except Exception:  # noqa: BLE001
            return []

    def _project_label(self, project_id: str | None) -> str:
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
        if not requested:
            raise ChatPolicyError(
                "this request needs a registered project; name one explicitly"
            )
        projects = self._tools.list_projects()
        for item in projects:
            if requested in (item.get("project_id"), item.get("name")):
                return item["project_id"]
        known = ", ".join(sorted(str(item.get("project_id")) for item in projects)) or "none"
        raise ChatPolicyError(
            f"no project {requested}; registered projects: {known}"
        )

    @staticmethod
    def _safe(label: str, operation, default):
        try:
            return operation()
        except Exception:  # noqa: BLE001
            return default


__all__ = [
    "ABNORMAL_VERDICTS",
    "BUDGET_STOP_MARKERS",
    "CONVERSATION_WINDOW",
    "HISTORY_CHARS",
    "HeuristicIntentRouter",
    "IntentModel",
    "KNOWN_STOP_REASONS",
    "LDChat",
    "MAX_GOAL_CHARS",
    "MAX_REPORTED_WORK_ITEMS",
    "ProjectRouting",
    "TERMINAL_GOAL_STATUSES",
    "_is_budget_stop",
    "_is_known_stop_reason",
    "_looks_like_local_content",
    "_safe_history",
    "_stop_signature",
]
