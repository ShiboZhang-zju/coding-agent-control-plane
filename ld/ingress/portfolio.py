"""Cross-project portfolio metrics, honest incomplete counts, and rendering."""
from __future__ import annotations

from typing import Any

from ld.chat_intent import ChatIntent, ChatIntentKind

from .constants import (
    ABNORMAL_VERDICTS,
    MAX_REPORTED_WORK_ITEMS,
    TERMINAL_GOAL_STATUSES,
    _is_budget_stop,
    _is_known_stop_reason,
)


class _PortfolioMixin:
    def _list_projects(self, intent, conversation, message):
        projects = self._tools.list_projects()
        if not projects:
            return ("No projects are registered yet. Add one with "
                    "`controlplane project add <name> <root>`."), \
                {"projects": []}, [], None
        lines = ["Current projects (all figures derived from the ledger):", ""]
        rows = []
        for item in projects:
            metrics = self._project_metrics(item["project_id"])
            counts = metrics["counts"]
            blocked = metrics["blocked_workitems"]
            abnormal = metrics["abnormal_verdict_workitems"]
            # Three separate numbers, because they mean three separate things.
            # The old single "needing attention" number read only
            # ``blocked_tasks``, so a rejected task and a stopped goal were both
            # invisible here even though the single-project view reported them.
            #
            # A number that could not be read is printed as "未知", never as 0:
            # "0 rejected" and "could not tell" are different statements, and
            # only one of them is safe to act on.
            def figure(value, known: bool, label: str = "") -> str:
                if not known:
                    return "未知"
                return str(value) + (f" {label}" if label else "")

            task_part = (f"{counts.get('total', item.get('task_count', 0))} tasks "
                         f"({counts.get('verified', 0)} verified, "
                         f"{counts.get('rejected', 0)} rejected, "
                         f"{counts.get('inconclusive', 0)} inconclusive)"
                         if metrics["counts_known"] else "tasks 计数未知")
            # The abnormal-verdict figure is qualified when the scan was
            # bounded: a count taken from a truncated scan is a lower bound, not
            # an exact figure, and must not be printed as one.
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
                f"{'' if metrics['complete'] else ' ⚠ 数据不完整'}")
            if metrics["read_error"]:
                lines.append(f"    读取失败：{metrics['read_error']}")
            if metrics.get("abnormal_detail_note"):
                lines.append(f"    {metrics['abnormal_detail_note']}")
            rows.append({"project_id": item["project_id"], "name": item.get("name"),
                         "active": item.get("active"), "counts": counts,
                         "counts_known": metrics["counts_known"],
                         "blocked": len(blocked),
                         "blocking_known": metrics["blocking_known"],
                         "abnormal_verdict": len(abnormal),
                         "tasks_known": metrics["tasks_known"],
                         "abnormal_detail_complete":
                             metrics["abnormal_detail_complete"],
                         "abnormal_detail_note": metrics["abnormal_detail_note"],
                         "needs_human_goals": len(metrics["needs_human_goals"]),
                         "goals_known": metrics["goals_known"],
                         "complete": metrics["complete"],
                         "unknown": list(metrics["unknown"]),
                         "read_error": metrics["read_error"],
                         "truncated": metrics["truncated"]})
        return "\n".join(lines), {"projects": rows}, [], None

    def _portfolio_status(self, intent, conversation, message):
        """Cross-project, read-only report.  Facts first, then judgement.

        The split is the point of this handler.  Everything under "Facts" is a
        ledger row read deterministically; everything under "Judgement" is
        marked as such and is derived from a fixed, stated rule, so a reader can
        disagree with the recommendation without doubting the numbers.  Where the
        ledger cannot support a conclusion the text says so instead of inventing
        a dependency or a severity.

        This intent needs no single project: it is exempt from the
        ``source=none`` → ``clarify`` rule by construction (see
        ``PORTFOLIO_INTENTS``), because "not about one project" is its subject.
        It creates nothing, resumes nothing, dispatches nothing.
        """
        projects = self._tools.list_projects()
        if not projects:
            return ("No projects are registered yet, so there is nothing to "
                    "summarise. Add one with "
                    "`controlplane project add <name> <root>`."), \
                {"projects": [], "portfolio": True}, [], None

        portfolio = []
        for item in projects:
            metrics = self._project_metrics(item["project_id"])
            portfolio.append({"project": item, "metrics": metrics})

        facts = self._portfolio_facts(portfolio)
        judgement = self._portfolio_judgement(portfolio)

        lines = ["跨项目只读汇总（全部数值来自 Ledger 确定性读取）", ""]
        lines.append("一、事实")
        lines.extend(facts["lines"])
        lines.append("")
        lines.append("二、判断（依据上面事实的固定规则，可被质疑）")
        lines.extend(judgement["lines"])
        if facts["unknowns"]:
            lines.append("")
            lines.append("三、暂无法判断")
            lines.extend(f"- {item}" for item in facts["unknowns"])
        lines.append("")
        lines.append("本次为只读汇总：未创建 Goal，未恢复任何 Goal，"
                     "未提交 WorkItem。")

        return "\n".join(lines), {
            "portfolio": True,
            "projects": [{"project_id": entry["project"]["project_id"],
                          "name": entry["project"].get("name"),
                          "active": entry["project"].get("active"),
                          "counts": entry["metrics"]["counts"],
                          "counts_known": entry["metrics"]["counts_known"],
                          "blocked": len(entry["metrics"]["blocked_workitems"]),
                          "blocking_known": entry["metrics"]["blocking_known"],
                          "abnormal_verdict": len(
                              entry["metrics"]["abnormal_verdict_workitems"]),
                          "tasks_known": entry["metrics"]["tasks_known"],
                          "abnormal_detail_complete":
                              entry["metrics"]["abnormal_detail_complete"],
                          "needs_human_goals": len(
                              entry["metrics"]["needs_human_goals"]),
                          "goals_known": entry["metrics"]["goals_known"],
                          "complete": entry["metrics"]["complete"],
                          "unknown": list(entry["metrics"]["unknown"]),
                          "read_error": entry["metrics"]["read_error"],
                          "goal_status_counts": entry["metrics"][
                              "goal_status_counts"],
                          "truncated": entry["metrics"]["truncated"]}
                         for entry in portfolio],
            "complete": facts["totals"]["complete"],
            "incomplete_projects": facts["totals"]["incomplete_projects"],
            "totals": facts["totals"],
            "priorities": judgement["priorities"],
            "unknowns": facts["unknowns"],
        }, [], None

    def _portfolio_facts(self, portfolio: list[dict]) -> dict:
        """Every number a portfolio answer may state, and nothing else.

        Totals are summed **only over projects whose read succeeded**.  A
        cross-project total that quietly added a zero for an unreadable project
        would be a precise-looking number nobody actually measured, so when any
        project is incomplete the headline says so and the affected quantity is
        reported as a lower bound rather than an exact figure.
        """
        lines: list[str] = []
        unknowns: list[str] = []
        totals = {"projects": len(portfolio), "work_items": 0, "verified": 0,
                  "rejected": 0, "inconclusive": 0, "blocked": 0,
                  "abnormal_verdict": 0, "needs_human_goals": 0,
                  "unfinished_goals": 0, "truncated_projects": [],
                  "incomplete_projects": [], "complete": True,
                  "unread_projects": []}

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
            # Only add what was actually read: a 0 for an unread project is the
            # exact failure mode this fix removes.
            if metrics["counts_known"]:
                totals["work_items"] += counts.get("total", 0)
                totals["verified"] += counts.get("verified", 0)
                totals["rejected"] += counts.get("rejected", 0)
                totals["inconclusive"] += counts.get("inconclusive", 0)
            if metrics["blocking_known"]:
                totals["blocked"] += len(metrics["blocked_workitems"])
            if metrics["tasks_known"]:
                totals["abnormal_verdict"] += len(
                    metrics["abnormal_verdict_workitems"])
            if metrics["goals_known"]:
                totals["needs_human_goals"] += len(metrics["needs_human_goals"])
                totals["unfinished_goals"] += len(metrics["unfinished_goals"])
            if metrics["truncated"]:
                totals["truncated_projects"].append(pid)

            lines.append("")
            lines.append(f"【{name}】{pid}"
                         f"{'' if project.get('active') else ' [已停用]'}")

            def figure(value, known: bool) -> str:
                return "未知" if not known else str(value)

            if metrics["counts_known"]:
                lines.append(
                    f"  任务 {counts.get('total', 0)} 个："
                    f"verified {counts.get('verified', 0)}、"
                    f"rejected {counts.get('rejected', 0)}、"
                    f"inconclusive {counts.get('inconclusive', 0)}、"
                    f"active {counts.get('active', 0)}、"
                    f"awaiting approval {counts.get('needs_approval', 0)}")
            else:
                lines.append("  任务计数：未知（未能读取项目进度）")
            if metrics.get("read_error"):
                lines.append(
                    f"  ⚠ 数据不完整（{metrics['read_error']}）："
                    "下列未知项不得当作 0 处理。")
                unknowns.append(
                    f"{name} 的部分数据未能读取（{metrics['read_error']}）："
                    f"未知项 = {', '.join(metrics['unknown'])}。"
                    "该项目的对应数字不是 0，而是没有读到。")
            if metrics["truncated"]:
                lines.append(
                    f"  ⚠ WorkItem 明细达到读取上限 {MAX_REPORTED_WORK_ITEMS}，"
                    "列表可能不完整（计数仍然正确）。")
            goal_counts = metrics["goal_status_counts"]
            if not metrics["goals_known"]:
                lines.append("  Goal：未知（未能读取 Goal 记录）")
            elif goal_counts:
                rendered = "、".join(f"{key} {value}"
                                     for key, value in sorted(goal_counts.items()))
                lines.append(f"  Goal {sum(goal_counts.values())} 个：{rendered}")
            else:
                lines.append("  Goal 0 个")

            if not metrics["blocking_known"]:
                lines.append("  阻塞：未知（未能读取阻塞信息）")
            elif metrics["blocked_workitems"]:
                lines.append("  阻塞（现在就需要人决定）：")
                for task in metrics["blocked_workitems"]:
                    flags = ", ".join(task.get("attention_flags") or []) or "unknown"
                    lines.append(f"    - {task['task_id']} "
                                 f"state={task.get('state')} "
                                 f"verdict={task.get('verdict')} flags={flags}")
            else:
                lines.append("  阻塞：无")

            if not metrics["tasks_known"]:
                lines.append("  异常验收：未知（未能读取任务明细）")
            elif metrics["abnormal_verdict_workitems"]:
                # The heading itself carries the qualification when the scan was
                # bounded: the enumeration may be missing older rows even though
                # the project-level counts are exact.
                suffix = ("" if metrics["abnormal_detail_complete"]
                          else "（明细可能不完整）")
                lines.append(f"  异常验收（历史结论，不必然是当前待办）{suffix}：")
                for task in metrics["abnormal_verdict_workitems"]:
                    lines.append(f"    - {task['task_id']} "
                                 f"verdict={task.get('verdict')} "
                                 f"{(task.get('title') or '')[:60]}")
                if metrics.get("abnormal_detail_note"):
                    lines.append(f"    ⚠ {metrics['abnormal_detail_note']}")
            elif not metrics["abnormal_detail_complete"]:
                # Nothing abnormal found in the part that was scanned, but the
                # scan was bounded: "none" is not an assertion we can make.
                lines.append("  异常验收：扫描范围内未见；明细可能不完整")
                if metrics.get("abnormal_detail_note"):
                    lines.append(f"    ⚠ {metrics['abnormal_detail_note']}")

            if not metrics["goals_known"]:
                pass  # already stated above
            elif metrics["unfinished_goals"]:
                lines.append("  未完成 Goal：")
                for goal in metrics["unfinished_goals"]:
                    text = (goal.get("goal_text") or "").replace("\n", " ")
                    lines.append(f"    - {goal['goal_id']} [{goal['status']}] "
                                 f"{text[:100]}")
                    stop = goal.get("stop_reason")
                    if stop:
                        lines.append(f"      停止原因：{stop[:120]}")
                    if goal.get("max_decisions") is not None:
                        lines.append(
                            f"      预算：decisions "
                            f"{goal.get('model_decision_count', 0)}/"
                            f"{goal.get('max_decisions')}、tasks "
                            f"{goal.get('task_count', 0)}/{goal.get('max_tasks')}")
            else:
                lines.append("  未完成 Goal：无")

            # What the ledger genuinely cannot tell us.
            for task in metrics["blocked_workitems"]:
                if task.get("state") == "unknown" or "dispatch" in str(
                        task.get("attention_flags") or ""):
                    unknowns.append(
                        f"{task['task_id']}（{name}）处于 {task.get('state')} / "
                        f"{task.get('queue_status')}：Ledger 未记录该作业是否真的"
                        "创建成功，需要查 Worker 侧日志才能定案。")

        def at_least(value: int, *known_flags: bool) -> str:
            """A total is exact only if every contributing read succeeded."""
            if all(known_flags):
                return str(value)
            return f"≥{value}（部分项目未读到）"

        counts_ok = not totals["unread_projects"]
        blocking_ok = all(entry["metrics"]["blocking_known"]
                          for entry in portfolio)
        tasks_ok = all(entry["metrics"]["tasks_known"] for entry in portfolio)
        # The *detail* enumeration is exact only if every project's scan ran to
        # completion; a bounded scan may be missing older abnormal rows, so the
        # abnormal-verdict total is a lower bound even when every read succeeded.
        abnormal_ok = tasks_ok and all(
            entry["metrics"]["abnormal_detail_complete"] for entry in portfolio)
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
            f"未完成 Goal {at_least(totals['unfinished_goals'], goals_ok)} 个。"))
        if totals["incomplete_projects"]:
            # Says plainly that the summary is partial: a cross-project report
            # must not look complete when one project could not be read.
            lines.insert(1, (
                f"⚠ 本汇总不完整：{', '.join(totals['incomplete_projects'])} "
                "读取失败，上述总计只覆盖读取成功的项目（以 ≥ 标注），"
                "不得当作全量精确值。"))
        if totals["truncated_projects"]:
            lines.insert(1, (
                f"注意：{'、'.join(totals['truncated_projects'])} 的 WorkItem 数"
                f"达到读取上限 {MAX_REPORTED_WORK_ITEMS}，上述计数可能不完整。"))
        return {"lines": lines, "totals": totals, "unknowns": unknowns}

    def _portfolio_judgement(self, portfolio: list[dict]) -> dict:
        """Priorities derived from the facts above by an explicit rule.

        The rule is stated in the output so the reader can audit it.  It only
        ranks *what the ledger shows*; it never asserts a dependency between
        projects, because the ledger records no such edge.
        """
        priorities: list[dict] = []
        for entry in portfolio:
            project = entry["project"]
            metrics = entry["metrics"]
            name = project.get("name")
            blocked = metrics["blocked_workitems"]
            needs_human = metrics["needs_human_goals"]
            abnormal = metrics["abnormal_verdict_workitems"]

            # Collect *reasons* first, then emit one entry per project at the most
            # urgent rank.  Emitting one entry per rule let a project appear twice
            # with contradictory priorities ("P3 budget" and "P4 history" for the
            # same project), which makes a ranking unusable.
            reasons: list[tuple[int, str, str]] = []

            # 1: an execution whose outcome is genuinely unknown outranks
            # everything else — acting on it twice may duplicate real work.
            uncertain = [task for task in blocked
                         if task.get("state") == "unknown"
                         or any("dispatch" in str(flag)
                                for flag in task.get("attention_flags") or [])]
            if uncertain:
                reasons.append((
                    1,
                    f"{len(uncertain)} 个任务状态未定"
                    f"（{', '.join(t['task_id'] for t in uncertain)}）："
                    "可能已创建作业但未被观测到，重复处理有重复投入风险",
                    "state=unknown / dispatch_unknown 且 queue_status 非 complete"))

            # 2: goals that stopped because the model asked for a human.  These
            # are decidable by a person reading the recorded stop reason.
            requested = [goal for goal in needs_human
                         if "request_human" in str(goal.get("last_action") or "")
                         or "human_required" in str(
                             goal.get("last_next_state") or "")]
            if requested:
                reasons.append((
                    2,
                    f"{len(requested)} 个 Goal 在等一个具体决定"
                    f"（{', '.join(g['goal_id'] for g in requested)}）",
                    "status=needs_human 且 last_decision.action=request_human"))

            # 3: goals stopped on exhausted budget.  Flagged as "do not simply
            # resume": resuming spends the same exhausted budget again.
            #
            # Only goals whose *recorded* stop reason actually names budget
            # exhaustion go here.  Classifying every non-``request_human`` goal
            # as "budget exhausted" mislabelled ``invalid_model_decision`` and
            # any unrecognised reason, and told the operator to weigh the budget
            # when the recorded cause was something else entirely.
            exhausted = [goal for goal in needs_human
                         if goal["goal_id"] not in
                         {g["goal_id"] for g in requested}
                         and _is_budget_stop(goal)]
            if exhausted:
                reasons.append((
                    3,
                    f"{len(exhausted)} 个 Goal 因预算耗尽停止"
                    f"（{', '.join(g['goal_id'] for g in exhausted)}）："
                    "恢复会再次耗尽同一预算，应先判断目标是否还值得继续",
                    "status=needs_human 且 last_decision.stop 含 budget"))

            # 3b: goals stopped for any *other* recorded reason, or for a reason
            # this code does not recognise.  Shown as recorded, marked 待核查 —
            # the report must not invent a cause it cannot read.
            other = [goal for goal in needs_human
                     if goal["goal_id"] not in
                     {g["goal_id"] for g in requested}
                     and not _is_budget_stop(goal)]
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
                    "status=needs_human 且停止原因不属于 lifetime budget exhausted"))

            if abnormal and not blocked:
                reasons.append((
                    4,
                    f"{len(abnormal)} 个任务验收未通过但当前不阻塞："
                    "属历史结论，是否重做由你决定",
                    "verdict in (rejected, inconclusive) 且不在 blocked_tasks"))

            if not reasons:
                continue
            # One entry per project: the most urgent rule wins, and the other
            # findings stay visible as extra bullets instead of a second rank.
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

        lines: list[str] = []
        if not priorities:
            lines.append("- 按当前规则没有需要排序的事项：Ledger 中没有阻塞、"
                         "没有待人工 Goal、没有异常验收。")
            return {"lines": lines, "priorities": []}

        lines.append("规则：先看「执行结果未知」（可能重复投入），再看「等一个具体"
                     "决定」，再看「预算耗尽（不要直接恢复）」，最后看「历史异常验收」。")
        lines.append("Ledger 未记录项目之间的依赖关系，因此这里不做跨项目依赖排序。")
        # Sort by rank *and return the sorted list*: the text was ordered while
        # the structured payload kept insertion order, so a console rendering the
        # data would show a different priority than the answer text.  Ranks are
        # zero-padded on comparison so "P10" would still sort after "P9".
        ordered = sorted(priorities,
                         key=lambda entry: int(str(entry["rank"])[1:]))
        for item in ordered:
            lines.append(f"- [{item['rank']}] {item['project']}：{item['why']}")
            lines.append(f"    依据：{item['basis']}")
            for also in item.get("also") or []:
                lines.append(f"    同时存在：{also}")
        return {"lines": lines, "priorities": ordered}

    def _project_metrics(self, project_id: str) -> dict:
        """One project's ledger state, classified into three disjoint buckets.

        The three buckets answer three *different* questions, and conflating them
        produced the defect this replaces (a global list that said "0 needing
        attention" while rejected work and stopped goals were sitting there):

        * ``blocked_workitems``      — execution is stuck or waiting on a human
          decision now (approval, ``dispatch_unknown``, suspected lost, a
          permission/auth refusal).  Something is *queued or undecidable*.
        * ``abnormal_verdict_workitems`` — the artifact was not accepted
          (``rejected`` / ``inconclusive``).  Historical unless it also blocks;
          re-submission is an owner's decision, not a queue state.
        * ``needs_human_goals``      — goals parked for a human.

        A work item appears in at most one of the two task buckets: a task whose
        verdict is bad *and* which is also blocked (the real
        ``inconclusive`` + ``needs_human`` overlap in this ledger) is reported
        once, as blocked, and its bad verdict is carried on the same record as
        ``verdict``.  Nothing is dropped; nothing is double counted.

        Every number comes from a deterministic ledger read.  The task scan is
        bounded by :data:`MAX_REPORTED_WORK_ITEMS` and reports ``truncated``
        rather than silently presenting a partial count as complete — reading
        only the newest 10 (``recent_tasks``) is what used to hide older
        rejections.
        """
        # ``get_project_progress`` supplies the counters *and* the blocking
        # flags.  A failure here used to fall back to ``{}``, which every reader
        # then rendered as "0 tasks, 0 verified, 0 rejected" — an exact-looking
        # number that was never read.  That is the same class of error as the
        # swallowed task read below, so it is reported rather than defaulted:
        # ``counts_known`` is False and no reader may print a precise zero.
        progress: dict = {}
        counts: dict = {}
        progress_error: str | None = None
        try:
            progress = self._tools.get_project_progress(project_id) or {}
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            progress_error = f"get_project_progress: {type(exc).__name__}: {exc}"
        counts_known = progress_error is None and isinstance(
            progress.get("counts"), dict) and bool(progress.get("counts"))
        if counts_known:
            counts = progress["counts"]

        # Full project task list, not ``recent_tasks`` (which is capped at 10).
        # A failure here is *reported*, never silently turned into "no tasks":
        # swallowing it produced a report that said "0 tasks" for a project with
        # rejected work, which is exactly the class of wrong number this fix is
        # about.  ``read_error`` makes the uncertainty visible instead.
        tasks: list[dict] = []
        tasks_error: str | None = None
        try:
            tasks = self._tools.get_project_tasks(
                project_id, limit=MAX_REPORTED_WORK_ITEMS) or []
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            tasks_error = f"get_project_tasks: {type(exc).__name__}: {exc}"
        tasks_known = tasks_error is None
        truncated = len(tasks) >= MAX_REPORTED_WORK_ITEMS
        read_error = "; ".join(
            item for item in (progress_error, tasks_error) if item) or None

        # ``blocked_tasks`` from ``get_project_progress`` is the **authority** on
        # what is blocked, and it is read independently of the task list.  The
        # previous version derived the blocked set by iterating the task list,
        # which coupled two separate reads: when ``get_project_tasks`` failed,
        # the blocked list came back empty and the project was reported as
        # "阻塞：无" even though the progress projection had just told us exactly
        # which tasks were stuck.  A known blocker must never be erased by a
        # failure in an unrelated read.
        blocking_known = progress_error is None
        blocked_rows = list(progress.get("blocked_tasks") or []) if blocking_known else []
        blocked_ids = {row.get("task_id") for row in blocked_rows}
        # Titles only exist on the task list, so they are the one thing a failed
        # ``get_project_tasks`` costs us; the blocking facts themselves survive.
        title_by_id = {task.get("task_id"): task.get("title")
                       for task in tasks}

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
            # Blocked tasks are reported once, under ``blocked``, with their bad
            # verdict carried along; only the rest can be "abnormal only".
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
            goals = self._goal_rows(project_id, include_completed=True)
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            goals_error = f"goals: {type(exc).__name__}: {exc}"
        goals_known = goals_error is None
        if goals_error:
            read_error = "; ".join(
                item for item in (read_error, goals_error) if item)
        unfinished = [goal for goal in goals
                      if goal["status"] not in TERMINAL_GOAL_STATUSES]
        needs_human = [goal for goal in goals if goal["status"] == "needs_human"]
        goal_status_counts: dict[str, int] = {}
        for goal in goals:
            key = str(goal["status"])
            goal_status_counts[key] = goal_status_counts.get(key, 0) + 1

        # Hitting the read bound means the scan stopped early, so the *detail*
        # list of abnormal verdicts may be missing older rows.  This is a
        # different statement from "the read failed": ``tasks_known`` stays True
        # and the confirmed aggregate counts are still exact — only the detail
        # enumeration is qualified.  Claiming an exact abnormal-verdict count
        # from a truncated scan would be the same overstatement this method is
        # being fixed for.
        abnormal_detail_complete = tasks_known and not truncated
        if truncated:
            abnormal_detail_note = (
                f"仅扫描前 {MAX_REPORTED_WORK_ITEMS} 条 WorkItem："
                "异常验收明细可能缺少更早的记录，不得视为精确清单"
                "（项目汇总计数仍然准确）")
        else:
            abnormal_detail_note = None

        # ``complete`` is the single flag a reader must consult before printing
        # any precise number.  It is False when *any* read failed, so a partial
        # report can never look like a complete one; ``unknown`` names exactly
        # which quantities are unknown rather than zero.
        unknown = [name for name, known in (
            ("task_counts", counts_known),
            ("work_items", tasks_known),
            ("blocked", blocking_known),
            ("goals", goals_known)) if not known]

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
            "work_items_total": (counts.get("total", len(tasks))
                                 if tasks_known or counts_known else None),
            "blocked_workitems": blocked,
            "abnormal_verdict_workitems": abnormal,
            "needs_human_goals": needs_human,
            "unfinished_goals": unfinished,
            "goals": goals,
            "goal_status_counts": goal_status_counts,
        }

    def _attention_items(self, progress: dict) -> list[dict]:
        """Everything a human should look at for one project, de-duplicated.

        Kept for the single-project handlers, which already hold a ``progress``
        dict.  It reads the *full* task list through :meth:`_project_metrics`
        when it knows the project, because ``progress['recent_tasks']`` is capped
        at 10 and would silently drop an older rejection.

        Order is deliberate: things waiting on a human *now* come first, then
        bad verdicts that are history.
        """
        project_id = progress.get("project_id") or progress.get("id")
        if project_id:
            metrics = self._project_metrics(project_id)
            return metrics["blocked_workitems"] + metrics[
                "abnormal_verdict_workitems"]
        # Fallback for callers that only have a progress dict: still merge the
        # two buckets and de-duplicate, but note that ``recent_tasks`` is short.
        items = [dict(task, attention_flags=list(task.get("attention_flags") or []))
                 for task in progress.get("blocked_tasks") or []]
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

    def _goal_rows(self, project_id: str, *,
                   include_completed: bool = True) -> list[dict]:
        """Goal rows with their *ledger* task verdicts attached.

        Completed goals are included by default: "what happened?" is a question
        about the ledger's history, and hiding a finished goal would make the
        chat report "no goals" for work the owner knows is done.
        """
        rows = []
        store = self._tools.service.store
        tasks_by_ref: dict[str, list[dict]] = {}
        for task in store.all():
            ref = (task.get("metadata") or {}).get("ld_goal_ref")
            if ref:
                tasks_by_ref.setdefault(ref, []).append(task)
        for goal in self._goals.find_by_project(project_id):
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
                "verified_tasks": sum(1 for task in goal_tasks
                                      if task.get("verdict") == "verified"),
                "tasks": [{"task_id": task.get("task_id"),
                           "state": task.get("state"),
                           "verdict": task.get("verdict")}
                          for task in sorted(goal_tasks,
                                             key=lambda t: t.get("created_at") or 0)],
                "last_action": last.get("action") if isinstance(last, dict) else None,
                "last_next_state": (last.get("next_state")
                                    if isinstance(last, dict) else None),
                "stop_reason": stop_reason,
            })
        return rows
