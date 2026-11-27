"""Pure deterministic text renderers for LD Chat turns.

Extracted from :mod:`ld.chat` in Phase 4A.  No SQLite access, no tool writes,
and no LLM calls: every function turns already-read structured facts into
human-readable markdown/text.
"""
from __future__ import annotations

import json
from typing import Any

from ld.portfolio import MAX_REPORTED_WORK_ITEMS


def render_list_projects(
    projects_with_metrics: list[tuple[dict, dict]],
) -> tuple[str, list[dict[str, Any]]]:
    lines = ["Current projects (all figures derived from the ledger):", ""]
    rows: list[dict[str, Any]] = []

    def figure(value, known: bool, label: str = "") -> str:
        if not known:
            return "未知"
        return str(value) + (f" {label}" if label else "")

    for item, metrics in projects_with_metrics:
        counts = metrics["counts"]
        blocked = metrics["blocked_workitems"]
        abnormal = metrics["abnormal_verdict_workitems"]
        task_part = (
            f"{counts.get('total', item.get('task_count', 0))} tasks "
            f"({counts.get('verified', 0)} verified, "
            f"{counts.get('rejected', 0)} rejected, "
            f"{counts.get('inconclusive', 0)} inconclusive)"
            if metrics["counts_known"] else "tasks 计数未知"
        )
        abnormal_figure = figure(len(abnormal), metrics["tasks_known"])
        if metrics["tasks_known"] and not metrics["abnormal_detail_complete"]:
            abnormal_figure = f"≥{len(abnormal)}（明细可能不完整）"
        lines.append(
            f"- {item.get('name')} ({item['project_id']})"
            f"{'' if item.get('active') else ' [disabled]'}: "
            f"{task_part}, "
            f"{figure(len(blocked), metrics['blocking_known'])} blocked, "
            f"{abnormal_figure} abnormal verdict, "
            f"{figure(len(metrics['needs_human_goals']), metrics['goals_known'])}"
            " goals needing a human"
            f"{'' if metrics['complete'] else ' ⚠ 数据不完整'}"
        )
        if metrics["read_error"]:
            lines.append(f"    读取失败：{metrics['read_error']}")
        if metrics.get("abnormal_detail_note"):
            lines.append(f"    {metrics['abnormal_detail_note']}")
        rows.append({
            "project_id": item["project_id"],
            "name": item.get("name"),
            "active": item.get("active"),
            "counts": counts,
            "counts_known": metrics["counts_known"],
            "blocked": len(blocked),
            "blocking_known": metrics["blocking_known"],
            "abnormal_verdict": len(abnormal),
            "tasks_known": metrics["tasks_known"],
            "abnormal_detail_complete": metrics["abnormal_detail_complete"],
            "abnormal_detail_note": metrics["abnormal_detail_note"],
            "needs_human_goals": len(metrics["needs_human_goals"]),
            "goals_known": metrics["goals_known"],
            "complete": metrics["complete"],
            "unknown": list(metrics["unknown"]),
            "read_error": metrics["read_error"],
            "truncated": metrics["truncated"],
        })
    return "\n".join(lines), rows


def render_portfolio_facts(
    portfolio: list[dict], totals: dict[str, Any]
) -> list[str]:
    lines: list[str] = []
    for entry in portfolio:
        project = entry["project"]
        metrics = entry["metrics"]
        counts = metrics["counts"]
        name = project.get("name")
        pid = project["project_id"]

        lines.append("")
        lines.append(
            f"【{name}】{pid}"
            f"{'' if project.get('active') else ' [已停用]'}"
        )
        if metrics["counts_known"]:
            lines.append(
                f"  任务 {counts.get('total', 0)} 个："
                f"verified {counts.get('verified', 0)}、"
                f"rejected {counts.get('rejected', 0)}、"
                f"inconclusive {counts.get('inconclusive', 0)}、"
                f"active {counts.get('active', 0)}、"
                f"awaiting approval {counts.get('needs_approval', 0)}"
            )
        else:
            lines.append("  任务计数：未知（未能读取项目进度）")
        if metrics.get("read_error"):
            lines.append(
                f"  ⚠ 数据不完整（{metrics['read_error']}）："
                "下列未知项不得当作 0 处理。"
            )
        if metrics["truncated"]:
            lines.append(
                f"  ⚠ WorkItem 明细达到读取上限 {MAX_REPORTED_WORK_ITEMS}，"
                "列表可能不完整（计数仍然正确）。"
            )
        goal_counts = metrics["goal_status_counts"]
        if not metrics["goals_known"]:
            lines.append("  Goal：未知（未能读取 Goal 记录）")
        elif goal_counts:
            rendered = "、".join(
                f"{key} {value}" for key, value in sorted(goal_counts.items())
            )
            lines.append(f"  Goal {sum(goal_counts.values())} 个：{rendered}")
        else:
            lines.append("  Goal 0 个")

        if not metrics["blocking_known"]:
            lines.append("  阻塞：未知（未能读取阻塞信息）")
        elif metrics["blocked_workitems"]:
            lines.append("  阻塞（现在就需要人决定）：")
            for task in metrics["blocked_workitems"]:
                flags = ", ".join(task.get("attention_flags") or []) or "unknown"
                lines.append(
                    f"    - {task['task_id']} "
                    f"state={task.get('state')} "
                    f"verdict={task.get('verdict')} flags={flags}"
                )
        else:
            lines.append("  阻塞：无")

        if not metrics["tasks_known"]:
            lines.append("  异常验收：未知（未能读取任务明细）")
        elif metrics["abnormal_verdict_workitems"]:
            suffix = "" if metrics["abnormal_detail_complete"] else "（明细可能不完整）"
            lines.append(f"  异常验收（历史结论，不必然是当前待办）{suffix}：")
            for task in metrics["abnormal_verdict_workitems"]:
                lines.append(
                    f"    - {task['task_id']} "
                    f"verdict={task.get('verdict')} "
                    f"{(task.get('title') or '')[:60]}"
                )
            if metrics.get("abnormal_detail_note"):
                lines.append(f"    ⚠ {metrics['abnormal_detail_note']}")
        elif not metrics["abnormal_detail_complete"]:
            lines.append("  异常验收：扫描范围内未见；明细可能不完整")
            if metrics.get("abnormal_detail_note"):
                lines.append(f"    ⚠ {metrics['abnormal_detail_note']}")

        if not metrics["goals_known"]:
            pass
        elif metrics["unfinished_goals"]:
            lines.append("  未完成 Goal：")
            for goal in metrics["unfinished_goals"]:
                text = (goal.get("goal_text") or "").replace("\n", " ")
                lines.append(
                    f"    - {goal['goal_id']} [{goal['status']}] {text[:100]}"
                )
                stop = goal.get("stop_reason")
                if stop:
                    lines.append(f"      停止原因：{stop[:120]}")
                if goal.get("max_decisions") is not None:
                    lines.append(
                        f"      预算：decisions "
                        f"{goal.get('model_decision_count', 0)}/"
                        f"{goal.get('max_decisions')}、tasks "
                        f"{goal.get('task_count', 0)}/{goal.get('max_tasks')}"
                    )
        else:
            lines.append("  未完成 Goal：无")

    def at_least(value: int, *known_flags: bool) -> str:
        if all(known_flags):
            return str(value)
        return f"≥{value}（部分项目未读到）"

    counts_ok = not totals["unread_projects"]
    blocking_ok = all(entry["metrics"]["blocking_known"] for entry in portfolio)
    tasks_ok = all(entry["metrics"]["tasks_known"] for entry in portfolio)
    abnormal_ok = tasks_ok and all(
        entry["metrics"]["abnormal_detail_complete"] for entry in portfolio
    )
    goals_ok = all(entry["metrics"]["goals_known"] for entry in portfolio)
    lines.insert(0, (
        f"共 {totals['projects']} 个项目、"
        f"{at_least(totals['work_items'], counts_ok)} 个 WorkItem："
        f"verified {at_least(totals['verified'], counts_ok)}、"
        f"rejected {at_least(totals['rejected'], counts_ok)}、"
        f"inconclusive {at_least(totals['inconclusive'], counts_ok)}；"
        f"当前阻塞 {at_least(totals['blocked'], blocking_ok)} 项、"
        f"异常验收 {at_least(totals['abnormal_verdict'], abnormal_ok)} 项、"
        f"待人工 Goal {at_least(totals['needs_human_goals'], goals_ok)} 个、"
        f"未完成 Goal {at_least(totals['unfinished_goals'], goals_ok)} 个。"
    ))
    if totals["incomplete_projects"]:
        lines.insert(1, (
            f"⚠ 本汇总不完整：{', '.join(totals['incomplete_projects'])} "
            "读取失败，上述总计只覆盖读取成功的项目（以 ≥ 标注），"
            "不得当作全量精确值。"
        ))
    if totals["truncated_projects"]:
        lines.insert(1, (
            f"注意：{'、'.join(totals['truncated_projects'])} 的 WorkItem 数"
            f"达到读取上限 {MAX_REPORTED_WORK_ITEMS}，上述计数可能不完整。"
        ))
    return lines


def render_portfolio_judgement(priorities: list[dict[str, Any]]) -> list[str]:
    if not priorities:
        return [
            "- 按当前规则没有需要排序的事项：Ledger 中没有阻塞、"
            "没有待人工 Goal、没有异常验收。"
        ]
    lines = [
        "规则：先看「执行结果未知」（可能重复投入），再看「等一个具体"
        "决定」，再看「预算耗尽（不要直接恢复）」，最后看「历史异常验收」。",
        "Ledger 未记录项目之间的依赖关系，因此这里不做跨项目依赖排序。",
    ]
    for item in priorities:
        lines.append(f"- [{item['rank']}] {item['project']}：{item['why']}")
        lines.append(f"    依据：{item['basis']}")
        for also in item.get("also") or []:
            lines.append(f"    同时存在：{also}")
    return lines


def render_portfolio_status(
    portfolio: list[dict],
    totals: dict[str, Any],
    unknowns: list[str],
    priorities: list[dict[str, Any]],
) -> str:
    lines = ["跨项目只读汇总（全部数值来自 Ledger 确定性读取）", ""]
    lines.append("一、事实")
    lines.extend(render_portfolio_facts(portfolio, totals))
    lines.append("")
    lines.append("二、判断（依据上面事实的固定规则，可被质疑）")
    lines.extend(render_portfolio_judgement(priorities))
    if unknowns:
        lines.append("")
        lines.append("三、暂无法判断")
        lines.extend(f"- {item}" for item in unknowns)
    lines.append("")
    lines.append(
        "本次为只读汇总：未创建 Goal，未恢复任何 Goal，未提交 WorkItem。"
    )
    return "\n".join(lines)


def render_project_status(
    *, project_id: str, progress: dict, goals: list[dict], blocked: list[dict]
) -> str:
    counts = progress.get("counts") or {}
    lines = [f"Project {progress.get('name')} ({project_id})", ""]
    lines.append(
        f"Tasks: {counts.get('total', 0)} total, {counts.get('active', 0)} active, "
        f"{counts.get('verified', 0)} verified, {counts.get('rejected', 0)} rejected, "
        f"{counts.get('inconclusive', 0)} inconclusive, "
        f"{counts.get('needs_approval', 0)} awaiting approval."
    )
    if goals:
        lines.append("")
        lines.append("Goals:")
        for goal in goals:
            lines.append(
                f"- {goal['goal_id']} [{goal['status']}]: "
                f"{goal['goal_text'][:160]} "
                f"({goal['task_count']} tasks, "
                f"{goal['verified_tasks']} verified)"
            )
    if blocked:
        lines.append("")
        lines.append("Needs attention:")
        for task in blocked:
            flags = ", ".join(task.get("attention_flags") or ["unknown"])
            lines.append(
                f"- {task['task_id']} ({task.get('state')}, "
                f"{task.get('verdict')}): {flags}"
            )
            if str(task.get("verdict")) in ("rejected", "inconclusive"):
                lines.append(
                    "  the control plane rejected this task's declared "
                    "assertions; review the failed assertion before resubmitting"
                )
    recent = progress.get("recent_tasks") or []
    if recent:
        lines.append("")
        lines.append("Most recent tasks:")
        for task in recent[:5]:
            lines.append(
                f"- {task['task_id']} {task.get('state')}"
                f"/{task.get('verdict')}: {task.get('title') or ''}".rstrip(": ")
            )
    narrative = progress.get("narrative_progress") or []
    if narrative:
        lines.append("")
        lines.append("Narrative progress (candidate knowledge, not a verdict):")
        for entry in narrative[:5]:
            lines.append(f"- {entry['title']} [{entry.get('verification')}]")
    return "\n".join(lines)


def render_explain_blockers(
    *, project_id: str, project_name: Any,
    blocked_details: list[tuple[dict, dict]], parked_goals: list[dict],
) -> str:
    lines = [f"Blocking items in {project_name} ({project_id}):", ""]
    if not blocked_details:
        lines.append("- Nothing is waiting for a human decision right now.")
    for task, status in blocked_details:
        lines.append(
            f"- {task['task_id']}: state={task.get('state')}, "
            f"verdict={task.get('verdict')}, "
            f"flags={', '.join(task.get('attention_flags') or []) or 'none'}"
        )
        for warning in status.get("warnings") or []:
            lines.append(f"  warning: {str(warning)[:200]}")
        for result in status.get("assertion_results") or []:
            if not result.get("passed", True):
                lines.append(
                    f"  failed assertion: {result.get('kind')} {result.get('target')}"
                )
    if parked_goals:
        lines.append("")
        lines.append("Goals stopped for a human:")
        for goal in parked_goals:
            lines.append(f"- {goal['goal_id']}: {goal['goal_text'][:160]}")
            if goal.get("stop_reason"):
                lines.append(f"  reason: {goal['stop_reason'][:300]}")
            lines.append(
                "  Say 'confirm' after I stage a resume, or resume it "
                "explicitly with `ld run-goal ... --resume`."
            )
    return "\n".join(lines)


def render_goal_status(*, project_id: str, goals: list[dict]) -> str:
    lines = [f"Goals of project {project_id}:", ""]
    for goal in goals:
        lines.append(
            f"- {goal['goal_id']} [{goal['status']}]: {goal['goal_text'][:200]}"
        )
        max_tasks = (
            goal["max_tasks"] if goal["max_tasks"] is not None else "not yet stamped"
        )
        max_decisions = (
            goal["max_decisions"]
            if goal["max_decisions"] is not None else "not yet stamped"
        )
        lines.append(
            f"  tasks {goal['task_count']}/{max_tasks}, decisions "
            f"{goal['model_decision_count']}/{max_decisions}, "
            f"verified {goal['verified_tasks']}, current task "
            f"{goal.get('current_task_id') or 'none'}"
        )
        if goal.get("last_action"):
            lines.append(
                f"  last step: {goal['last_action']} ({goal.get('last_next_state')})"
            )
        if goal.get("stop_reason"):
            lines.append(f"  stop reason: {goal['stop_reason'][:300]}")
    return "\n".join(lines)


def render_task_status(*, status: dict, recall: dict | None, recall_refs: list[dict]) -> str:
    lines = [f"Task {status['task_id']} ({status.get('project_id')})", ""]
    lines.append(
        f"Worker state: {status.get('state')}; "
        f"control-plane verdict: {status.get('verdict')}; "
        f"queue: {status.get('queue_status')}"
    )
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
            lines.append(
                f"- [{mark}] {result.get('kind')} {result.get('target')}"
                + (f" = {result.get('value')}" if result.get("value") else "")
            )
    elif status.get("assertions"):
        lines.append("")
        lines.append(
            "No assertion results recorded yet; the verdict cannot be "
            "treated as a pass on Worker state alone."
        )
    if status.get("verdict") == "verified":
        lines.append("")
        lines.append(
            "This verdict is the control plane's independent acceptance "
            "of the declared assertions, not a guarantee of general code quality."
        )
    elif status.get("verdict") in ("rejected", "inconclusive"):
        lines.append("")
        lines.append(
            f"The verdict {status['verdict']!r} was produced by the "
            "control plane from the declared assertions; the Worker's "
            "own final state is not a success claim. A resubmission "
            "needs the underlying failure fixed, not a retry."
        )
    if recall is not None:
        attempts = [ref for ref in recall_refs if ref.get("object_type") == "attempt"]
        sessions = [ref for ref in recall_refs if ref.get("object_type") == "session"]
        evidence = [ref for ref in recall_refs if ref.get("object_type") == "evidence"]
        lines.append("")
        lines.append(
            f"Recall links: {len(attempts)} attempt(s), "
            f"{len(sessions)} session reference(s), "
            f"{len(evidence)} Ledger evidence row(s). Use their ids for "
            "an on-demand detail read; long history is not injected here."
        )
    return "\n".join(lines)


def render_knowledge_query(*, project_id: str, chosen: list[dict]) -> str:
    lines = [f"Project knowledge in {project_id} (most relevant first):", ""]
    for entry in chosen:
        lines.append(
            f"- [{entry['kind']}/{entry['verification']}] "
            f"{entry['title']} (v{entry['version']}, id {entry['id']})"
        )
        body = (entry.get("body") or "").strip().replace("\n", " ")
        lines.append(f"  {body[:400]}")
        if entry.get("evidence_refs"):
            lines.append("  evidence: " + ", ".join(entry["evidence_refs"][:5]))
        if entry.get("source"):
            lines.append(f"  source: {str(entry['source'])[:200]}")
    lines.append("")
    lines.append(
        "Only entries marked 'verified' may be treated as a trusted "
        "rule. Candidate knowledge is a proposal until evidence is confirmed."
    )
    return "\n".join(lines)


def render_staged_submit_goal(
    *, project_label: str, project_id: str, goal_text: str, goal_id: str
) -> str:
    return (
        "我理解这是要在这个项目开始工作：\n"
        f"  项目名称：{project_label}\n"
        f"  项目 ID：{project_id}\n"
        f"  Goal 正文：{goal_text}\n"
        f"  目标 ID：{goal_id}\n\n"
        "如果这不是你的意思，回复 'cancel'。回复 'confirm' 才会创建；"
        "目前还没有创建或派发任何东西，也不会在这里授予预算。"
    )


def render_submit_goal_created(
    *, project_id: str, goal_id: str, goal_text: str, goal: dict,
    existing: dict, other_unfinished: list[dict],
) -> str:
    status = goal.get("status")
    lines = []
    if existing:
        lines.append(
            f"Goal {goal_id} already exists for project {project_id} "
            f"(status: {status}). I reused it instead of creating a second one."
        )
    else:
        lines.append(f"Goal {goal_id} created for project {project_id}: {goal_text}")
    if other_unfinished:
        lines.append("")
        lines.append(
            "Note: this project also has other unfinished goals; they "
            "are not replaced by this one:"
        )
        for item in other_unfinished:
            lines.append(
                f"- {item.get('goal_id')} [{item.get('status')}]: "
                f"{(item.get('goal_text') or '')[:160]}"
            )
    if status in ("needs_human", "failed"):
        lines.append("")
        lines.append(
            "This goal is currently stopped. Automatic advancement "
            "will not resume it; a human must resume it explicitly."
        )
    elif status == "completed":
        lines.append("")
        lines.append(
            "This goal is already completed; nothing new will be dispatched."
        )
    else:
        lines.append("")
        lines.append(
            "The LD goal runner will advance it automatically, one "
            "bounded decision at a time, whenever the observed state "
            "changes. Progress and verdicts come from the ledger; ask "
            "me again later to read them."
        )
    lines.append("")
    if goal.get("max_decisions_total") or goal.get("max_tasks_total"):
        lines.append(
            "Lifetime budget: "
            f"{goal.get('max_decisions_total') or 'default'} decisions / "
            f"{goal.get('max_tasks_total') or 'default'} task submissions. It "
            "is stamped once and never extended by asking again."
        )
    else:
        lines.append(
            "The lifetime budget is stamped when the LD first advances "
            "this goal (bounded decisions and task submissions); it is "
            "never extended by asking again."
        )
    return "\n".join(lines)


def render_staged_resume_goal(
    *, project_label: str, project_id: str, goal_id: str, goal: dict
) -> str:
    last_json = json.dumps(
        goal.get("last_decision") or {}, ensure_ascii=False, default=str
    )[:300]
    return (
        "这个 Goal 已停止，恢复前请你确认：\n"
        f"  项目名称：{project_label}\n"
        f"  项目 ID：{project_id}\n"
        f"  Goal 正文：{goal.get('goal_text') or ''}\n"
        f"  目标 ID：{goal_id}\n"
        f"上一步：{last_json}\n\n"
        "回复 'confirm'（或 '确认'）才会恢复，回复 'cancel' 则保持停止。"
        "恢复不会增加该 Goal 的预算。本次确认只对这一次暂停有效。"
    )
