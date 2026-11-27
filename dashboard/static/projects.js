/* Overview, sidebar navigation, and project-detail views (ES Module). */

import { state } from "./state.js";
import {
  I18N,
  $,
  clear,
  el,
  filterSelect,
  flash,
  fmtRelative,
  fmtTime,
  idLine,
  kvGrid,
  label,
  num,
  pill,
  uniqueValues,
  emptyState,
  cssEscape,
} from "./dom.js";
import { runtimeLivenessBadge } from "./runtime_status.js";

let _hooks = {
  selectProject: function () {},
  openGoalHandling: function () {},
};

export function configureProjects(hooks) {
  _hooks = Object.assign({}, _hooks, hooks || {});
}

// ------------------------------------------------------------------ //
// summary strip
// ------------------------------------------------------------------ //
const SUMMARY_KEYS = [
  { key: "projects", label: "项目总数", hint: "账本（Ledger）中注册的 工作项目（Project）" },
  { key: "active_goals", label: "活跃 工作目标（Goal）", hint: "状态 = 进行中（active）" },
  { key: "active_work_items", label: "进行中的 工作任务（WorkItem）",
    hint: "排队中 / 正在启动 / 运行中 / 等待审批" },
  { key: "attention_items", label: "待人工处理",
    hint: "目标待处理、待审批、验收未通过 / 结果不确定、失联" },
  { key: "rejected", label: "验收未通过（rejected）", hint: "验收器（Verifier）判定未通过" },
  { key: "inconclusive", label: "结果不确定（inconclusive）", hint: "无法判定（缺断言或无产物）" },
];

function summaryCard(item, value, hint, tone) {
  return el("div", { class: "summary-card" + (tone ? " tone-" + tone : "") }, [
    el("span", { class: "summary-label", text: item.label }),
    el("strong", { class: "summary-value", text: String(value) }),
    el("span", { class: "summary-hint", text: hint }),
  ]);
}

export function renderSummary() {
  const grid = clear($("summaryGrid"));
  if (!state.overview) {
    SUMMARY_KEYS.forEach(function (item) {
      grid.appendChild(summaryCard(item, "—", "尚未加载"));
    });
    return;
  }
  const totals = state.overview.totals || {};
  SUMMARY_KEYS.forEach(function (item) {
    let tone = "";
    const value = totals[item.key];
    if (item.key === "attention_items" && value > 0) tone = "bad";
    if (item.key === "rejected" && value > 0) tone = "bad";
    if (item.key === "inconclusive" && value > 0) tone = "warn";
    if (item.key === "active_work_items" && value > 0) tone = "info";
    grid.appendChild(summaryCard(item, num(value), item.hint, tone));
  });
  const runtime = state.overview.runtime || (state.health && state.health.runtime) || null;
  grid.appendChild(el("div", { class: "summary-extra" }, [
    el("span", { class: "muted", text: "人工介入细分：" }),
    pill("attentionFlag", "needs_human", "待人工处理"),
    pill("attentionFlag", "needs_approval", "待审批"),
    pill("attentionFlag", "dispatch_unknown", "派发状态不明"),
    pill("attentionFlag", "suspected_lost", "疑似失联"),
    pill("attentionFlag", "session_binding_conflict", "会话绑定冲突"),
    el("span", { class: "sep", text: "·" }),
    runtimeLivenessBadge(runtime),
  ]));
}

// ------------------------------------------------------------------ //
// project nav
// ------------------------------------------------------------------ //
export function renderNav() {
  const nav = clear($("projectNav"));
  const projects = state.overview ? state.overview.projects : [];
  $("projectCount").textContent = projects.length ? String(projects.length) : "";

  nav.appendChild(el("button", {
    class: "nav-item nav-all" + (state.selectedProjectId === null ? " is-active" : ""),
    attrs: { type: "button" },
    onClick: function () { _hooks.selectProject(null); },
  }, [
    el("span", { class: "nav-name", text: "全部项目 · 总览" }),
    el("span", { class: "nav-meta", text: projects.length + " 个" }),
  ]));

  if (!projects.length) {
    nav.appendChild(el("p", { class: "placeholder", text: "Ledger 中还没有 Project。" }));
    return;
  }

  projects.forEach(function (project) {
    const active = project.project_id === state.selectedProjectId;
    const sub = el("span", { class: "nav-sub" }, [
      el("span", { text: I18N.count(project.task_count, "个任务") }),
      el("span", { class: "sep", text: "·" }),
      el("span", { text: I18N.count(project.goal_count, "个目标") }),
      project.attention_count > 0
        ? el("span", { class: "tag tag-bad", text: project.attention_count + " 待处理" })
        : null,
    ]);
    const meta = el("span", { class: "nav-meta" }, [
      project.active_task_count > 0
        ? el("span", { class: "dot dot-info", title: "活动任务 " + project.active_task_count })
        : null,
      project.has_blocker
        ? el("span", { class: "dot dot-bad", title: "有需要人工处理的事项" })
        : null,
      el("span", { text: label("projectStatus", project.active ? "active" : "inactive") }),
    ]);
    nav.appendChild(el("button", {
      class: "nav-item" + (active ? " is-active" : ""),
      attrs: { type: "button" },
      title: project.name,
      onClick: function () { _hooks.selectProject(project.project_id); },
    }, [
      el("span", { class: "nav-name", text: project.name }),
      sub,
      el("span", { class: "nav-time", text: project.last_activity_at
        ? "更新 " + fmtTime(project.last_activity_at) : "无时间戳" }),
      meta,
    ]));
  });
}

// ------------------------------------------------------------------ //
// overview
// ------------------------------------------------------------------ //
function goalCell(project) {
  const goal = project.current_goal;
  if (!goal) return el("span", { class: "muted", text: "无目标" });
  return el("div", {}, [
    el("div", { class: "clamp-2", text: goal.summary || "(空目标)" }),
    el("div", { class: "cell-sub" }, [
      pill("goalStatus", goal.status),
      idLine(goal.goal_id, "goal_id"),
    ]),
  ]);
}

function goalStatusCell(project) {
  const counts = project.goal_status_counts || {};
  const keys = Object.keys(counts);
  if (!keys.length) return el("span", { class: "muted", text: "—" });
  const box = el("div", { class: "pill-row" });
  keys.sort().forEach(function (key) {
    box.appendChild(pill("goalStatus", key, null, " × " + counts[key]));
  });
  return box;
}

function distributionCell(counts) {
  const c = counts || {};
  const box = el("div", { class: "dist" });
  const order = [
    ["verified", "verdict", "ok"], ["rejected", "verdict", "bad"],
    ["inconclusive", "verdict", "warn"], ["pending", "verdict", "muted"],
    ["active", "goalStatus", "info"], ["needs_human", "goalStatus", "warn"],
    ["needs_approval", "goalStatus", "warn"],
  ];
  let shown = 0;
  order.forEach(function (entry) {
    const value = c[entry[0]];
    if (!value) return;
    shown += 1;
    const info = I18N.translate(entry[1], entry[0]);
    box.appendChild(el("span", {
      class: "dist-item tone-" + entry[2],
      attrs: { title: entry[0] },
    }, [
      el("span", { class: "dist-key", text: info.text }),
      el("span", { class: "dist-val", text: String(value) }),
    ]));
  });
  if (!shown) box.appendChild(el("span", { class: "muted", text: "无任务" }));
  return box;
}

function recentTaskCell(project) {
  const task = project.recent_task;
  if (!task) return el("span", { class: "muted", text: "无任务" });
  return el("div", {}, [
    el("div", { class: "clamp-1", text: task.title || "(无标题)" }),
    el("div", { class: "cell-sub" }, [pill("taskState", task.state),
                                      pill("verdict", task.verdict)]),
    el("div", { class: "cell-sub" }, [idLine(task.task_id, "task_id")]),
  ]);
}

function projectTable(projects) {
  const table = el("table", { class: "table table-projects" });
  table.appendChild(el("thead", {}, [el("tr", {}, [
    el("th", { text: "工作项目（Project）" }),
    el("th", { text: "当前 工作目标（Goal）" }),
    el("th", { text: "目标状态" }),
    el("th", { text: "工作任务（WorkItem）状态分布" }),
    el("th", { text: "最近任务" }),
    el("th", { text: "需要人工处理" }),
    el("th", { text: "最近活动" }),
  ])]));
  const body = el("tbody");

  projects.forEach(function (project) {
    const row = el("tr", {
      class: "row-clickable",
      title: "打开 " + project.name,
    });
    row.addEventListener("click", function () { _hooks.selectProject(project.project_id); });

    row.appendChild(el("td", {}, [
      el("button", {
        class: "link-btn",
        attrs: { type: "button" },
        text: project.name,
        onClick: function (event) {
          event.stopPropagation();
          _hooks.selectProject(project.project_id);
        },
      }),
      el("div", { class: "cell-sub" }, [idLine(project.project_id, "project_id")]),
    ]));

    row.appendChild(el("td", { class: "cell-goal" }, [goalCell(project)]));
    row.appendChild(el("td", {}, [goalStatusCell(project)]));
    row.appendChild(el("td", {}, [distributionCell(project.task_counts)]));
    row.appendChild(el("td", { class: "cell-recent" }, [recentTaskCell(project)]));

    const attentionCell = el("td");
    if (project.attention_count > 0) {
      attentionCell.appendChild(
        el("span", { class: "tag tag-bad", text: project.attention_count + " 项待处理" }));
    } else {
      attentionCell.appendChild(el("span", { class: "muted", text: "无需介入" }));
    }
    row.appendChild(attentionCell);

    row.appendChild(el("td", { class: "cell-time" }, [
      el("div", { text: project.last_activity_at
        ? fmtTime(project.last_activity_at) : "无可信时间戳" }),
      project.last_activity_at
        ? el("div", { class: "cell-sub", text: fmtRelative(project.last_activity_at) })
        : null,
    ]));
    body.appendChild(row);
  });

  table.appendChild(body);
  return el("div", { class: "table-wrap" }, [table]);
}

export function renderOverview() {
  const view = clear($("overviewView"));
  if (!state.overview) return;
  const projects = state.overview.projects || [];
  if (!projects.length) {
    view.appendChild(emptyState(
      "这个账本（Ledger）里还没有工作项目",
      "本页面只展示账本中真实存在的项目。用 controlplane_cli.py project add 注册项目后刷新即可。"));
    return;
  }
  view.appendChild(el("section", { class: "panel" }, [
    el("div", { class: "panel-head" }, [
      el("h2", { text: "项目列表" }),
      el("p", { class: "muted",
                text: "任务数只是任务数，不是项目完成度——Ledger 不提供工作量度量。" }),
    ]),
    projectTable(projects),
  ]));
  view.appendChild(attentionPanel(state.overview.attention || [], "全局人工介入区"));
}

// ------------------------------------------------------------------ //
// attention
// ------------------------------------------------------------------ //
export function attentionPanel(items, title) {
  const panel = el("section", { class: "panel panel-attention" }, [
    el("div", { class: "panel-head" }, [
      el("h2", { text: title }),
      el("p", { class: "muted",
                text: "状态保持原始类型：审批与失联需要不同的处理动作，不会被合并成一个“失败”。" }),
    ]),
  ]);
  if (!items.length) {
    panel.appendChild(el("p", { class: "placeholder", text: "当前没有需要人工介入的事项。" }));
    return panel;
  }
  const list = el("ul", { class: "attention-list" });
  items.forEach(function (item) {
    const flags = (item.flags || []).map(function (flag) {
      return pill("attentionFlag", flag);
    });
    const statusKind = item.kind === "goal" ? "goalStatus" : "taskState";
    list.appendChild(el("li", { class: "attention-item" }, [
      el("div", { class: "attention-main" }, [
        el("div", { class: "attention-title" }, [
          pill(statusKind, item.status,
               item.kind === "goal" ? "工作目标" : "工作任务"),
          item.verdict ? pill("verdict", item.verdict) : null,
          el("span", { class: "attention-project",
                       text: item.project_name || item.project_id }),
        ]),
        item.title ? el("div", { class: "attention-text", text: item.title }) : null,
        item.detail ? el("div", { class: "attention-detail", text: item.detail }) : null,
        el("div", { class: "pill-row" }, flags),
      ]),
      el("div", { class: "attention-side" }, [
        idLine(item.object_id, item.kind === "goal" ? "goal_id" : "task_id"),
        el("div", { class: "cell-sub",
                    text: item.updated_at ? fmtTime(item.updated_at) : "" }),
      ]),
    ]));
  });
  panel.appendChild(list);
  return panel;
}

// ------------------------------------------------------------------ //
// project detail
// ------------------------------------------------------------------ //
export function goalExecutionStage(goal, detail) {
  if (goal.status === "completed") {
    return { label: "目标已完成", tone: "ok",
             note: "工作目标（Goal）已到终态；不会再被自动唤醒。" };
  }
  if (goal.status === "needs_human") {
    return { label: "目标待人工处理", tone: "warn",
             note: goal.stop_reason || "需要人工负责人（Human Owner）处理。" };
  }
  const task = (detail.tasks || []).find(function (item) {
    return item.task_id === goal.current_task_id;
  });
  if (task && ["queued", "starting", "running", "waiting_for_approval",
               "dispatch_unknown"].indexOf(task.state) >= 0) {
    return { label: "执行器（Worker）正在执行", tone: "info",
             note: "执行状态：" + label("taskState", task.state) +
               " · 验收结论：" + label("verdict", task.verdict || "pending") };
  }
  if (task && task.verdict === "verified") {
    return { label: "验收器（Verifier）已验收通过", tone: "ok",
             note: "账本（Ledger）判定 verdict = verified（验收通过）；"
               + "等待目标的后续状态。" };
  }
  if ((goal.decision_count || 0) > 0 || (goal.task_count || 0) > 0) {
    return { label: "目标正在推进", tone: "info",
             note: "状态来自目标与账本；心跳仅反映进程存活，不代表任务验收结论。" };
  }
  if (goal.linked_task_count) {
    return { label: "调度器（LD）已转发工作任务", tone: "info",
             note: I18N.count(goal.linked_task_count, "个工作任务") + "与这个目标关联；"
               + "验收结论以账本为准。" };
  }
  const chat = (state.health && state.health.chat) || {};
  if (chat.intent_model_configured === false) {
    return { label: "目标已创建 · 模型未配置", tone: "warn",
             note: "本 Dashboard 未配置模型；调度进程状态请参考顶部运行时心跳。" };
  }
  return { label: "目标已创建 · 等待调度进程", tone: "muted",
           note: "尚无推进记录；调度进程状态请参考顶部运行时心跳。" };
}

function goalsPanel(detail) {
  const goals = detail.goals || [];
  const panel = el("section", { class: "panel" }, [
    el("div", { class: "panel-head" }, [
      el("h2", { text: "B. 工作目标（Goal）列表" }),
      filterSelect("goalFilter", state.goalFilter,
        ["all"].concat(uniqueValues(goals.map(function (g) { return g.status; }))),
        "全部状态", function (value) { state.goalFilter = value; renderDetail(); },
        "goalStatus"),
    ]),
  ]);
  if (!goals.length) {
    panel.appendChild(el("p", { class: "placeholder", text: "这个项目还没有工作目标。" }));
    return panel;
  }
  const rows = goals.filter(function (goal) {
    return state.goalFilter === "all" || goal.status === state.goalFilter;
  });
  if (!rows.length) {
    panel.appendChild(el("p", { class: "placeholder", text: "没有符合筛选条件的工作目标。" }));
    return panel;
  }
  const table = el("table", { class: "table" });
  table.appendChild(el("thead", {}, [el("tr", {}, [
    el("th", { text: "目标（Goal）" }),
    el("th", { text: "目标状态" }),
    el("th", { text: "执行阶段" }),
    el("th", { text: "决策次数" }),
    el("th", { text: "任务数" }),
    el("th", { text: "当前任务" }),
    el("th", { text: "停止/等待原因" }),
    el("th", { text: "处理" }),
    el("th", { text: "最后更新" }),
  ])]));
  const body = el("tbody");
  rows.forEach(function (goal) {
    const stage = goalExecutionStage(goal, detail);
    const decisionCell = el("td", {}, [
      el("div", { text: String(goal.decision_count) + " 次总计" }),
      el("div", { class: "cell-sub", text: "模型决策 " + goal.model_decision_count +
        " · 人工恢复 " + goal.resume_count }),
    ]);
    if (goal.max_decisions_total !== null && goal.max_decisions_total !== undefined) {
      decisionCell.appendChild(
        el("div", { class: "cell-sub", text: "上限 " + goal.max_decisions_total + " 次" }));
    }
    const taskCell = el("td", {}, [el("div", { text: String(goal.task_count) })]);
    if (goal.max_tasks_total !== null && goal.max_tasks_total !== undefined) {
      taskCell.appendChild(
        el("div", { class: "cell-sub", text: "上限 " + goal.max_tasks_total + " 个" }));
    }
    if (goal.linked_task_count) {
      const linkBox = el("div", { class: "pill-row" });
      Object.keys(goal.linked_task_counts || {}).sort().forEach(function (key) {
        linkBox.appendChild(pill(["verdict", "taskState"], key, null,
          " × " + goal.linked_task_counts[key]));
      });
      taskCell.appendChild(linkBox);
      (goal.linked_task_ids || []).slice(0, 3).forEach(function (taskId) {
        taskCell.appendChild(el("div", { class: "cell-sub" }, [
          el("button", {
            class: "link-btn mono small",
            attrs: { type: "button" },
            text: taskId,
            onClick: function () { focusTask(taskId); },
          }),
        ]));
      });
    } else {
      taskCell.appendChild(el("div", { class: "cell-sub muted",
        text: "尚无调度器（LD）转发的工作任务" }));
    }
    const currentCell = el("td", { class: "cell-id" });
    if (goal.current_task_id) {
      currentCell.appendChild(el("button", {
        class: "link-btn mono small",
        attrs: { type: "button" },
        text: goal.current_task_id,
        onClick: function () { focusTask(goal.current_task_id); },
      }));
    } else {
      currentCell.appendChild(el("span", { class: "muted", text: "—" }));
    }
    const reasonCell = el("td");
    if (goal.stop_reason) {
      reasonCell.appendChild(
        el("div", { class: "text-warn clamp-3", text: goal.stop_reason }));
    } else {
      reasonCell.appendChild(el("span", { class: "muted", text: "—" }));
    }
    if (goal.last_action) {
      reasonCell.appendChild(el("div", { class: "cell-sub",
        text: "最后决策：" + goal.last_action +
          (goal.last_next_state ? " → " + goal.last_next_state : "") }));
    }

    const handlingCell = el("td", { class: "cell-action" });
    if (goal.status === "needs_human") {
      handlingCell.appendChild(el("button", {
        class: "btn btn-small btn-primary goal-handle-btn",
        attrs: { type: "button",
                 "aria-label": "处理目标 " + goal.goal_id,
                 title: "查看停止原因、验收结果与证据" },
        dataset: { goalId: goal.goal_id },
        text: "处理",
        onClick: function () {
          _hooks.openGoalHandling(detail.project.project_id, goal.goal_id);
        },
      }));
    } else if (goal.status === "failed") {
      handlingCell.appendChild(el("button", {
        class: "btn btn-small ghost goal-handle-btn",
        attrs: { type: "button",
                 "aria-label": "查看目标 " + goal.goal_id },
        dataset: { goalId: goal.goal_id },
        text: "查看",
        onClick: function () {
          _hooks.openGoalHandling(detail.project.project_id, goal.goal_id);
        },
      }));
    } else {
      handlingCell.appendChild(el("span", { class: "muted", text: "—" }));
    }

    body.appendChild(el("tr", {}, [
      el("td", {}, [
        el("div", { class: "clamp-3", text: goal.summary || "(空目标)" }),
        el("div", { class: "cell-sub" }, [idLine(goal.goal_id, "goal_id")]),
        el("div", { class: "cell-sub muted", text: "goal_ref " + (goal.goal_ref || "—") }),
      ]),
      el("td", {}, [pill("goalStatus", goal.status)]),
      el("td", { class: "goal-stage" }, [
        el("div", { class: "pill pill-" + stage.tone, text: stage.label }),
        el("div", { class: "stage-note clamp-3", text: stage.note }),
      ]),
      decisionCell,
      taskCell,
      currentCell,
      reasonCell,
      handlingCell,
      el("td", { class: "cell-time", text: fmtTime(goal.updated_at) }),
    ]));
  });
  table.appendChild(body);
  panel.appendChild(el("div", { class: "table-wrap" }, [table]));
  return panel;
}

function tasksPanel(detail) {
  const tasks = detail.tasks || [];
  const panel = el("section", { class: "panel" }, [
    el("div", { class: "panel-head" }, [
      el("h2", { text: "C. 工作任务（WorkItem）列表" }),
      filterSelect("taskFilter", state.taskFilter,
        ["all"].concat(uniqueValues(tasks.map(function (t) { return t.state; })),
          uniqueValues(tasks.map(function (t) { return t.verdict; }))),
        "全部状态 / 判定", function (value) { state.taskFilter = value; renderDetail(); }),
    ]),
  ]);
  if (!tasks.length) {
    panel.appendChild(el("p", { class: "placeholder", text: "这个项目还没有工作任务。" }));
    return panel;
  }
  const rows = tasks.filter(function (task) {
    if (state.taskFilter === "all") return true;
    return task.state === state.taskFilter || task.verdict === state.taskFilter;
  });
  if (!rows.length) {
    panel.appendChild(el("p", { class: "placeholder", text: "没有符合筛选条件的工作任务。" }));
    return panel;
  }
  const table = el("table", { class: "table" });
  table.appendChild(el("thead", {}, [el("tr", {}, [
    el("th", { text: "任务（Task）" }),
    el("th", { text: "执行状态" }),
    el("th", { text: "验收结论" }),
    el("th", { text: "队列状态" }),
    el("th", { text: "尝试 / 会话" }),
    el("th", { text: "工作区 / 上下文" }),
    el("th", { text: "需要注意" }),
    el("th", { text: "创建时间" }),
  ])]));
  const body = el("tbody");
  rows.forEach(function (task) {
    const tr = el("tr", { attrs: { id: "task-row-" + task.task_id } });
    tr.appendChild(el("td", {}, [
      el("div", { class: "clamp-2", text: task.title || "(无标题)" }),
      el("div", { class: "cell-sub" }, [idLine(task.task_id, "task_id")]),
    ]));
    tr.appendChild(el("td", {}, [pill("taskState", task.state)]));
    tr.appendChild(el("td", {}, [
      pill("verdict", task.verdict),
      el("div", { class: "cell-sub muted", text: task.has_effective_prompt
        ? "有效提示词已冻结" : "无冻结提示词" }),
    ]));
    tr.appendChild(el("td", { class: "cell-id" }, [
      el("span", { class: "mono small", text: task.queue_status
        ? label("queueStatus", task.queue_status) : "—" }),
    ]));

    const attemptCell = el("td", { class: "cell-id" });
    attemptCell.appendChild(task.current_attempt_id
      ? el("span", { class: "mono small", text: task.current_attempt_id })
      : el("span", { class: "muted", text: "—" }));
    attemptCell.appendChild(el("div", { class: "cell-sub" }, [
      el("button", {
        class: "link-btn small",
        attrs: { type: "button" },
        text: "查看 Session",
        onClick: function () { focusSessions(task.task_id); },
      }),
    ]));
    tr.appendChild(attemptCell);

    tr.appendChild(el("td", { class: "cell-id" }, [
      el("div", { class: "mono small", text: task.workspace_id || "—" }),
      el("div", { class: "cell-sub", text: "上下文版本 v" + (task.context_version === null ||
        task.context_version === undefined ? "—" : task.context_version) }),
    ]));

    const attentionCell = el("td");
    if (task.attention_flags && task.attention_flags.length) {
      attentionCell.appendChild(el("div", { class: "pill-row" },
        task.attention_flags.map(function (flag) {
          return pill("attentionFlag", flag);
        })));
    } else {
      attentionCell.appendChild(el("span", { class: "muted", text: "—" }));
    }
    if (task.warnings && task.warnings.length) {
      attentionCell.appendChild(el("div", {
        class: "cell-sub text-warn clamp-2", text: task.warnings.join("；") }));
    }
    tr.appendChild(attentionCell);
    tr.appendChild(el("td", { class: "cell-time", text: fmtTime(task.created_at) }));
    body.appendChild(tr);
  });
  table.appendChild(body);
  panel.appendChild(el("div", { class: "table-wrap" }, [table]));
  return panel;
}

function sessionsPanel(detail) {
  const sessions = detail.sessions || [];
  const panel = el("section", { class: "panel", attrs: { id: "sessions-panel" } }, [
    el("div", { class: "panel-head" }, [
      el("h2", { text: "D. 会话 / 执行器（Session / Worker）" }),
      el("p", { class: "muted",
                text: "账本记录的是绑定关系，不是心跳；存在会话引用（SessionReference）不代表执行器在线。" }),
    ]),
  ]);
  if (!sessions.length) {
    panel.appendChild(el("p", { class: "placeholder",
                               text: "这个项目还没有观测到会话引用。" }));
    return panel;
  }
  const table = el("table", { class: "table" });
  table.appendChild(el("thead", {}, [el("tr", {}, [
    el("th", { text: "会话引用（SessionReference）" }),
    el("th", { text: "工作任务 / 尝试" }),
    el("th", { text: "执行器（Worker）" }),
    el("th", { text: "绑定状态" }),
    el("th", { text: "存活" }),
    el("th", { text: "观测时间" }),
  ])]));
  const body = el("tbody");
  sessions.forEach(function (ref) {
    const linkCell = el("td", { class: "cell-id" });
    if (ref.work_item_id) {
      linkCell.appendChild(el("button", {
        class: "link-btn mono small",
        attrs: { type: "button" },
        text: ref.work_item_id,
        onClick: function () { focusTask(ref.work_item_id); },
      }));
    } else {
      linkCell.appendChild(el("span", { class: "muted", text: "—" }));
    }
    linkCell.appendChild(
      el("div", { class: "mono small muted", text: ref.attempt_id || "无尝试记录" }));

    body.appendChild(el("tr", {
      attrs: { id: "session-row-" + ref.session_reference_id },
      dataset: { taskId: ref.work_item_id || "" },
    }, [
      el("td", {}, [
        el("div", { class: "cell-sub" },
          [idLine(ref.session_reference_id, "session_reference_id")]),
        el("div", { class: "mono small muted clamp-1",
                    text: "会话 ID " + (ref.session_id || "—") }),
      ]),
      linkCell,
      el("td", {}, [
        el("div", { text: ref.worker_instance_id || "—" }),
        el("div", { class: "cell-sub",
                    text: (ref.adapter || "—") + " · 节点 " + (ref.node_id || "—") }),
      ]),
      el("td", {}, [pill("bindingStatus", ref.binding_status)]),
      el("td", {}, [
        el("span", { class: "muted", text: "未知" }),
        el("div", { class: "cell-sub muted", text: "无心跳数据" }),
      ]),
      el("td", { class: "cell-time", text: fmtTime(ref.observed_at) }),
    ]));
  });
  table.appendChild(body);
  panel.appendChild(el("div", { class: "table-wrap" }, [table]));
  return panel;
}

function memoryCard(name, value, hint, tone) {
  return el("div", { class: "memory-card" + (tone ? " tone-" + tone : "") }, [
    el("span", { class: "memory-label", text: name }),
    el("strong", { class: "memory-value", text: value }),
    el("span", { class: "memory-hint", text: hint }),
  ]);
}

function memoryPanel(detail) {
  const memory = detail.memory || {};
  const panel = el("section", { class: "panel" }, [
    el("div", { class: "panel-head" }, [
      el("h2", { text: "E. 项目记忆（Project Memory）摘要" }),
      el("p", { class: "muted",
                text: "只显示计数与条目元数据；知识正文不在本页面展示。" }),
    ]),
    el("div", { class: "memory-grid" }, [
      memoryCard("上下文版本", num(memory.context_version), "派发时冻结的版本号"),
      memoryCard("条目总数", num(memory.total), "全部上下文条目"),
      memoryCard("已验证", num(memory.verified), "已由证据支撑", "ok"),
      memoryCard("待确认", num(memory.candidate), "待确认", "warn"),
      memoryCard("未验证", num(memory.unverified), "未验证", "muted"),
      memoryCard("待合并", num(memory.needs_merge), "并发冲突待人工合并", "bad"),
    ]),
  ]);
  const entries = memory.entries || [];
  if (!entries.length) {
    panel.appendChild(el("p", { class: "placeholder", text: "这个项目还没有上下文条目。" }));
    return panel;
  }
  const table = el("table", { class: "table table-compact" });
  table.appendChild(el("thead", {}, [el("tr", {}, [
    el("th", { text: "标题" }),
    el("th", { text: "类型" }),
    el("th", { text: "验证等级" }),
    el("th", { text: "安全域" }),
    el("th", { text: "版本" }),
    el("th", { text: "更新时间" }),
  ])]));
  const body = el("tbody");
  entries.forEach(function (entry) {
    const titleCell = el("td", {}, [
      el("div", { class: "clamp-2", text: entry.title || "(无标题)" }),
    ]);
    if (entry.needs_merge) {
      titleCell.appendChild(el("span", { class: "tag tag-bad", text: "待合并" }));
    }
    titleCell.appendChild(
      el("div", { class: "cell-sub" }, [idLine(entry.entry_id, "entry_id")]));
    body.appendChild(el("tr", {}, [
      titleCell,
      el("td", {}, [pill("entryKind", entry.kind)]),
      el("td", {}, [pill("verification", entry.verification)]),
      el("td", {}, [pill("securityDomain", entry.security_domain)]),
      el("td", { text: entry.version === null || entry.version === undefined
        ? "—" : String(entry.version) }),
      el("td", { class: "cell-time", text: fmtTime(entry.updated_at) }),
    ]));
  });
  table.appendChild(body);
  panel.appendChild(el("div", { class: "table-wrap" }, [table]));
  return panel;
}

export function renderDetail() {
  const view = clear($("detailView"));
  const detail = state.detail;
  if (!detail) {
    view.appendChild(el("p", { class: "placeholder", text: "正在加载项目详情…" }));
    return;
  }
  const project = detail.project;

  view.appendChild(el("div", { class: "detail-head" }, [
    el("div", {}, [
      el("h1", { text: project.name }),
      el("div", { class: "detail-ids" }, [
        idLine(project.project_id, "project_id"),
        el("span", { class: "sep", text: "·" }),
        pill("projectStatus", project.active ? "active" : "inactive"),
      ]),
    ]),
    el("div", { class: "detail-head-right" }, [
      el("button", {
        class: "btn btn-ghost",
        attrs: { type: "button" },
        text: "← 返回总览",
        onClick: function () { _hooks.selectProject(null); },
      }),
    ]),
  ]));

  const goalCounts = detail.goal_status_counts || {};
  const goalCountText = Object.keys(goalCounts).length
    ? Object.keys(goalCounts).sort().map(function (key) {
      return key + " × " + goalCounts[key];
    }).join("，")
    : "无 Goal";

  view.appendChild(el("section", { class: "panel" }, [
    el("div", { class: "panel-head" }, [el("h2", { text: "A. 项目概要" })]),
    kvGrid([
      ["上下文版本", num(project.context_version)],
      ["默认适配器（Adapter）", project.default_adapter || "—"],
      ["并发上限", project.concurrency_limit === null ||
        project.concurrency_limit === undefined ? "—" : String(project.concurrency_limit)],
      ["目标总数", String((detail.goals || []).length)],
      ["目标状态分布", goalCountText],
      ["阻塞任务数", String((detail.blocked_tasks || []).length)],
      ["最近活动", project.last_activity_at
        ? fmtTime(project.last_activity_at) : "无可信时间戳"],
      ["创建时间", fmtTime(project.created_at)],
    ]),
    el("p", { class: "note",
              text: "不展示项目进度百分比：任务数量不代表项目实际工作量。" }),
  ]));

  view.appendChild(goalsPanel(detail));
  view.appendChild(tasksPanel(detail));
  view.appendChild(sessionsPanel(detail));
  view.appendChild(memoryPanel(detail));
  view.appendChild(attentionPanel(detail.attention || [], "F. 本项目的待人工处理事项"));
}

// ------------------------------------------------------------------ //
// navigation focus helpers
// ------------------------------------------------------------------ //
export function focusTask(taskId, attempt) {
  if (!taskId) return;
  const row = document.getElementById("task-row-" + taskId);
  if (row) {
    flash(row);
    return;
  }
  if (state.taskFilter !== "all") {
    state.taskFilter = "all";
    renderDetail();
    setTimeout(function () { focusTask(taskId, attempt); }, 0);
  }
  if (attempt) return;
}

export function focusSessions(taskId) {
  if (!taskId) return;
  const rows = document.querySelectorAll('[data-task-id="' + cssEscape(taskId) + '"]');
  if (rows.length) {
    flash(rows[0]);
    return;
  }
  const panel = document.getElementById("sessions-panel");
  if (panel) panel.scrollIntoView({ block: "start", behavior: "smooth" });
}
