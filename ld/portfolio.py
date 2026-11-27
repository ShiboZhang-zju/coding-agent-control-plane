"""Cross-project portfolio aggregation and deterministic rule judgement.

Extracted from :mod:`ld.chat` in Phase 4A as the single source of truth for
cross-project read-only metrics, goal status rollups, abnormal-verdict buckets,
and priority ranking.  Shared with :mod:`dashboard.projections` (respecting the
``ld <- dashboard`` DAG direction).
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: Safety bound on a single project's WorkItem read (matches LDTools maximum).
MAX_REPORTED_WORK_ITEMS = 200

#: Verdicts that mean "the control plane did not accept this artifact".
ABNORMAL_VERDICTS = ("rejected", "inconclusive")

#: Goal statuses that are finished (not "unfinished work").
TERMINAL_GOAL_STATUSES = ("completed", "cancelled", "failed")

#: Recorded stop-reason substrings indicating lifetime budget exhaustion.
BUDGET_STOP_MARKERS = (
    "lifetime decision budget exhausted",
    "budget exhausted",
    "budget_exhausted",
    "decision budget",
)
KNOWN_STOP_REASONS = ("request_human", "human_required") + BUDGET_STOP_MARKERS


def goal_status_counts(goals: list[Mapping[str, Any]]) -> dict[str, int]:
    """Count goals by status without inventing missing keys."""
    counts: dict[str, int] = {}
    for goal in goals:
        status = str(goal.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    return counts


def _is_budget_stop(goal: Mapping[str, Any]) -> bool:
    """True only when the *recorded* reason says the budget ran out."""
    reason = str(goal.get("stop_reason") or "").lower()
    if not reason:
        return False
    return any(marker in reason for marker in BUDGET_STOP_MARKERS)


def _is_known_stop_reason(reason: str) -> bool:
    """Whether a recorded reason is one this module can name confidently."""
    lowered = str(reason or "").lower()
    return any(marker in lowered for marker in KNOWN_STOP_REASONS)


def collect_goal_rows(
    tools, goals_store, project_id: str, *, include_completed: bool = True
) -> list[dict[str, Any]]:
    """Goal rows for one project with ledger task verdicts attached."""
    rows: list[dict[str, Any]] = []
    store = tools.service.store
    tasks_by_ref: dict[str, list[dict]] = {}
    for task in store.all():
        ref = (task.get("metadata") or {}).get("ld_goal_ref")
        if ref:
            tasks_by_ref.setdefault(ref, []).append(task)
    for goal in goals_store.find_by_project(project_id):
        status = goal.get("status")
        if not include_completed and status in ("completed", "failed"):
            continue
        goal_tasks = tasks_by_ref.get(goal.get("goal_ref"), [])
        last = goal.get("last_decision") or {}
        stop_reason = None
        if isinstance(last, dict) and last.get("stop"):
            stop_reason = str(last.get("stop"))
        elif isinstance(goal.get("stop_reason"), str):
            stop_reason = goal["stop_reason"]
        rows.append({
            "goal_id": goal.get("goal_id"),
            "goal_ref": goal.get("goal_ref"),
            "status": status,
            "goal_text": goal.get("goal_text") or "",
            "task_count": goal.get("task_count", 0),
            "model_decision_count": goal.get("model_decision_count", 0),
            "max_decisions": goal.get("max_decisions_total"),
            "max_tasks": goal.get("max_tasks_total"),
            "current_task_id": goal.get("current_task_id"),
            "verified_tasks": sum(
                1 for task in goal_tasks if task.get("verdict") == "verified"
            ),
            "tasks": [
                {
                    "task_id": task.get("task_id"),
                    "state": task.get("state"),
                    "verdict": task.get("verdict"),
                }
                for task in sorted(
                    goal_tasks, key=lambda t: t.get("created_at") or 0
                )
            ],
            "last_action": last.get("action") if isinstance(last, dict) else None,
            "last_next_state": (
                last.get("next_state") if isinstance(last, dict) else None
            ),
            "stop_reason": stop_reason,
        })
    return rows


def collect_project_metrics(
    tools, goals_store, project_id: str, *,
    goal_rows_fn=None,
) -> dict[str, Any]:
    """One project's ledger state classified into three disjoint buckets."""
    progress: dict = {}
    counts: dict = {}
    progress_error: str | None = None
    try:
        progress = tools.get_project_progress(project_id) or {}
    except Exception as exc:  # noqa: BLE001 - reported, not swallowed
        progress_error = f"get_project_progress: {type(exc).__name__}: {exc}"
    counts_known = (
        progress_error is None
        and isinstance(progress.get("counts"), dict)
        and bool(progress.get("counts"))
    )
    if counts_known:
        counts = progress["counts"]

    tasks: list[dict] = []
    tasks_error: str | None = None
    try:
        tasks = tools.get_project_tasks(
            project_id, limit=MAX_REPORTED_WORK_ITEMS
        ) or []
    except Exception as exc:  # noqa: BLE001 - reported, not swallowed
        tasks_error = f"get_project_tasks: {type(exc).__name__}: {exc}"
    tasks_known = tasks_error is None
    truncated = len(tasks) >= MAX_REPORTED_WORK_ITEMS
    read_error = "; ".join(
        item for item in (progress_error, tasks_error) if item
    ) or None

    blocking_known = progress_error is None
    blocked_rows = list(progress.get("blocked_tasks") or []) if blocking_known else []
    blocked_ids = {row.get("task_id") for row in blocked_rows}
    title_by_id = {task.get("task_id"): task.get("title") for task in tasks}

    blocked: list[dict] = [
        {
            "task_id": row.get("task_id"),
            "title": title_by_id.get(row.get("task_id")),
            "state": row.get("state"),
            "verdict": row.get("verdict"),
            "queue_status": row.get("queue_status"),
            "attention_flags": list(row.get("attention_flags") or []),
        }
        for row in blocked_rows
    ]

    abnormal: list[dict] = []
    for task in tasks:
        task_id = task.get("task_id")
        verdict = task.get("verdict")
        if task_id in blocked_ids:
            continue
        if verdict in ABNORMAL_VERDICTS:
            abnormal.append({
                "task_id": task_id,
                "title": task.get("title"),
                "state": task.get("state"),
                "verdict": verdict,
                "queue_status": task.get("queue_status"),
                "attention_flags": [f"verdict:{verdict}"],
            })

    goals: list[dict] = []
    goals_error: str | None = None
    try:
        if goal_rows_fn is not None:
            goals = goal_rows_fn(project_id, include_completed=True)
        else:
            goals = collect_goal_rows(
                tools, goals_store, project_id, include_completed=True
            )
    except Exception as exc:  # noqa: BLE001 - reported, not swallowed
        goals_error = f"goals: {type(exc).__name__}: {exc}"
    goals_known = goals_error is None
    if goals_error:
        read_error = "; ".join(item for item in (read_error, goals_error) if item)
    unfinished = [
        goal for goal in goals if goal["status"] not in TERMINAL_GOAL_STATUSES
    ]
    needs_human = [goal for goal in goals if goal["status"] == "needs_human"]
    status_counts = goal_status_counts(goals)

    abnormal_detail_complete = tasks_known and not truncated
    if truncated:
        abnormal_detail_note = (
            f"仅扫描前 {MAX_REPORTED_WORK_ITEMS} 条 WorkItem："
            "异常验收明细可能缺少更早的记录，不得视为精确清单"
            "（项目汇总计数仍然准确）"
        )
    else:
        abnormal_detail_note = None

    unknown = [
        name for name, known in (
            ("task_counts", counts_known),
            ("work_items", tasks_known),
            ("blocked", blocking_known),
            ("goals", goals_known),
        ) if not known
    ]

    return {
        "project_id": project_id,
        "counts": counts,
        "counts_known": counts_known,
        "tasks_known": tasks_known,
        "blocking_known": blocking_known,
        "goals_known": goals_known,
        "complete": not unknown,
        "unknown": unknown,
        "truncated": truncated,
        "abnormal_detail_complete": abnormal_detail_complete,
        "abnormal_detail_note": abnormal_detail_note,
        "read_error": read_error,
        "work_items_total": (
            counts.get("total", len(tasks))
            if tasks_known or counts_known else None
        ),
        "blocked_workitems": blocked,
        "abnormal_verdict_workitems": abnormal,
        "needs_human_goals": needs_human,
        "unfinished_goals": unfinished,
        "goals": goals,
        "goal_status_counts": status_counts,
    }


def collect_attention_items(
    progress: dict, *, metrics_fn=None
) -> list[dict[str, Any]]:
    """Everything a human should look at for one project, de-duplicated."""
    project_id = progress.get("project_id") or progress.get("id")
    if project_id and metrics_fn is not None:
        metrics = metrics_fn(project_id)
        return metrics["blocked_workitems"] + metrics["abnormal_verdict_workitems"]
    items = [
        dict(task, attention_flags=list(task.get("attention_flags") or []))
        for task in progress.get("blocked_tasks") or []
    ]
    seen = {task.get("task_id") for task in items}
    for task in progress.get("recent_tasks") or []:
        verdict = task.get("verdict")
        if verdict not in ABNORMAL_VERDICTS:
            continue
        if task.get("task_id") in seen:
            continue
        seen.add(task.get("task_id"))
        items.append({**task, "attention_flags": [f"verdict:{verdict}"]})
    return items


def aggregate_portfolio_facts(portfolio: list[dict]) -> dict[str, Any]:
    """Sum verified/blocked/abnormal/goal totals over projects whose read succeeded."""
    unknowns: list[str] = []
    totals: dict[str, Any] = {
        "projects": len(portfolio), "work_items": 0, "verified": 0,
        "rejected": 0, "inconclusive": 0, "blocked": 0,
        "abnormal_verdict": 0, "needs_human_goals": 0,
        "unfinished_goals": 0, "truncated_projects": [],
        "incomplete_projects": [], "complete": True,
        "unread_projects": [],
    }
    for entry in portfolio:
        project = entry["project"]
        metrics = entry["metrics"]
        counts = metrics["counts"]
        name = project.get("name")
        pid = project["project_id"]
        if not metrics["complete"]:
            totals["complete"] = False
            totals["incomplete_projects"].append(pid)
        if not metrics["counts_known"]:
            totals["unread_projects"].append(pid)
        if metrics["counts_known"]:
            totals["work_items"] += counts.get("total", 0)
            totals["verified"] += counts.get("verified", 0)
            totals["rejected"] += counts.get("rejected", 0)
            totals["inconclusive"] += counts.get("inconclusive", 0)
        if metrics["blocking_known"]:
            totals["blocked"] += len(metrics["blocked_workitems"])
        if metrics["tasks_known"]:
            totals["abnormal_verdict"] += len(metrics["abnormal_verdict_workitems"])
        if metrics["goals_known"]:
            totals["needs_human_goals"] += len(metrics["needs_human_goals"])
            totals["unfinished_goals"] += len(metrics["unfinished_goals"])
        if metrics["truncated"]:
            totals["truncated_projects"].append(pid)
        if metrics.get("read_error"):
            unknowns.append(
                f"{name} 的部分数据未能读取（{metrics['read_error']}）："
                f"未知项 = {', '.join(metrics['unknown'])}。"
                "该项目的对应数字不是 0，而是没有读到。"
            )
        for task in metrics["blocked_workitems"]:
            if task.get("state") == "unknown" or "dispatch" in str(
                task.get("attention_flags") or ""
            ):
                unknowns.append(
                    f"{task['task_id']}（{name}）处于 {task.get('state')} / "
                    f"{task.get('queue_status')}：Ledger 未记录该作业是否真的"
                    "创建成功，需要查 Worker 侧日志才能定案。"
                )
    return {"totals": totals, "unknowns": unknowns}


def judge_portfolio(portfolio: list[dict]) -> list[dict[str, Any]]:
    """Rank projects deterministically from ledger facts (one entry per project)."""
    priorities: list[dict[str, Any]] = []
    for entry in portfolio:
        project = entry["project"]
        metrics = entry["metrics"]
        name = project.get("name")
        blocked = metrics["blocked_workitems"]
        needs_human = metrics["needs_human_goals"]
        abnormal = metrics["abnormal_verdict_workitems"]

        reasons: list[tuple[int, str, str]] = []

        uncertain = [
            task for task in blocked
            if task.get("state") == "unknown"
            or any("dispatch" in str(flag) for flag in task.get("attention_flags") or [])
        ]
        if uncertain:
            reasons.append((
                1,
                f"{len(uncertain)} 个任务状态未定"
                f"（{', '.join(t['task_id'] for t in uncertain)}）："
                "可能已创建作业但未被观测到，重复处理有重复投入风险",
                "state=unknown / dispatch_unknown 且 queue_status 非 complete",
            ))

        requested = [
            goal for goal in needs_human
            if "request_human" in str(goal.get("last_action") or "")
            or "human_required" in str(goal.get("last_next_state") or "")
        ]
        if requested:
            reasons.append((
                2,
                f"{len(requested)} 个 Goal 在等一个具体决定"
                f"（{', '.join(g['goal_id'] for g in requested)}）",
                "status=needs_human 且 last_decision.action=request_human",
            ))

        requested_ids = {g["goal_id"] for g in requested}
        exhausted = [
            goal for goal in needs_human
            if goal["goal_id"] not in requested_ids and _is_budget_stop(goal)
        ]
        if exhausted:
            reasons.append((
                3,
                f"{len(exhausted)} 个 Goal 因预算耗尽停止"
                f"（{', '.join(g['goal_id'] for g in exhausted)}）："
                "恢复会再次耗尽同一预算，应先判断目标是否还值得继续",
                "status=needs_human 且 last_decision.stop 含 budget",
            ))

        other = [
            goal for goal in needs_human
            if goal["goal_id"] not in requested_ids and not _is_budget_stop(goal)
        ]
        if other:
            described = []
            for goal in other:
                reason = (goal.get("stop_reason") or "").strip()
                if not reason:
                    reason = "未记录停止原因"
                elif not _is_known_stop_reason(reason):
                    reason = f"未识别的停止原因：{reason}"
                described.append(f"{goal['goal_id']}（{reason}）")
            reasons.append((
                3,
                f"{len(other)} 个 Goal 等待人工处理，停止原因以记录为准："
                f"{'；'.join(described)}。原因未明确前按「待核查」对待，"
                "不要假定为预算耗尽",
                "status=needs_human 且停止原因不属于 lifetime budget exhausted",
            ))

        if abnormal and not blocked:
            reasons.append((
                4,
                f"{len(abnormal)} 个任务验收未通过但当前不阻塞："
                "属历史结论，是否重做由你决定",
                "verdict in (rejected, inconclusive) 且不在 blocked_tasks",
            ))

        if not reasons:
            continue
        reasons.sort(key=lambda item: item[0])
        rank, why, basis = reasons[0]
        extra = [text for _, text, _ in reasons[1:]]
        priorities.append({
            "rank": f"P{rank}",
            "project_id": project["project_id"],
            "project": name,
            "why": why,
            "basis": basis,
            "also": extra,
        })

    return sorted(priorities, key=lambda entry: int(str(entry["rank"])[1:]))


def build_portfolio_response_facts(
    portfolio: list[dict],
    agg: dict[str, Any],
    priorities: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble the whitelisted structured facts payload for portfolio_status."""
    return {
        "portfolio": True,
        "projects": [
            {
                "project_id": entry["project"]["project_id"],
                "name": entry["project"].get("name"),
                "active": entry["project"].get("active"),
                "counts": entry["metrics"]["counts"],
                "counts_known": entry["metrics"]["counts_known"],
                "blocked": len(entry["metrics"]["blocked_workitems"]),
                "blocking_known": entry["metrics"]["blocking_known"],
                "abnormal_verdict": len(entry["metrics"]["abnormal_verdict_workitems"]),
                "tasks_known": entry["metrics"]["tasks_known"],
                "abnormal_detail_complete": entry["metrics"]["abnormal_detail_complete"],
                "needs_human_goals": len(entry["metrics"]["needs_human_goals"]),
                "goals_known": entry["metrics"]["goals_known"],
                "complete": entry["metrics"]["complete"],
                "unknown": list(entry["metrics"]["unknown"]),
                "read_error": entry["metrics"]["read_error"],
                "goal_status_counts": entry["metrics"]["goal_status_counts"],
                "truncated": entry["metrics"]["truncated"],
            }
            for entry in portfolio
        ],
        "complete": agg["totals"]["complete"],
        "incomplete_projects": agg["totals"]["incomplete_projects"],
        "totals": agg["totals"],
        "priorities": priorities,
        "unknowns": agg["unknowns"],
    }


__all__ = [
    "ABNORMAL_VERDICTS",
    "BUDGET_STOP_MARKERS",
    "KNOWN_STOP_REASONS",
    "MAX_REPORTED_WORK_ITEMS",
    "TERMINAL_GOAL_STATUSES",
    "_is_budget_stop",
    "_is_known_stop_reason",
    "aggregate_portfolio_facts",
    "build_portfolio_response_facts",
    "collect_attention_items",
    "collect_goal_rows",
    "collect_project_metrics",
    "goal_status_counts",
    "judge_portfolio",
]
