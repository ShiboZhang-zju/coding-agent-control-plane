/* needs_human goal handling modal (read-only view + two-step staged resume). */

import { state, chatSaveSession } from "./state.js";
import { getJson, chatJson } from "./api.js";
import { $, clear, el, kvGrid, label, num, pill } from "./dom.js";

let _hooks = {
  refresh: function () {},
  focusTask: function () {},
  chatError: function () {},
  loadChatConversation: function () { return Promise.resolve(); },
};

export function configureHandling(hooks) {
  _hooks = Object.assign({}, _hooks, hooks || {});
}

export function handlingStatus(text) {
  const node = $("goalHandlingStatus");
  if (node) node.textContent = text || "";
}

export function closeGoalHandling() {
  const modal = $("goalHandling");
  if (modal) modal.hidden = true;
  state.handling = null;
  $("goalHandlingConfirm").hidden = true;
  $("goalHandlingConfirmText").textContent = "";
  handlingStatus("");
}

export function goalHandlingTaskCard(task) {
  const card = el("div", {
    class: "goal-task-card",
    dataset: { taskId: task.task_id },
  });
  card.appendChild(el("div", { class: "pill-row" }, [
    el("button", {
      class: "link-btn mono small",
      attrs: { type: "button" },
      text: task.task_id,
      onClick: function () {
        closeGoalHandling();
        _hooks.focusTask(task.task_id);
      },
    }),
    pill("taskState", task.state, "执行状态"),
    pill("verdict", task.verdict, "验收结论"),
    task.queue_status ? pill("queueStatus", task.queue_status, "队列") : null,
  ]));
  if (task.attention_flags && task.attention_flags.length) {
    card.appendChild(el("div", { class: "pill-row" },
      task.attention_flags.map(function (flag) {
        return pill("attentionFlag", flag);
      })));
  }
  const failures = task.failed_assertions || [];
  if (failures.length) {
    card.appendChild(el("div", {
      class: "cell-sub assertion-fail",
      text: "验收器（Verifier）未通过的检查项（" + failures.length + "）：",
    }));
    const list = el("ul");
    failures.forEach(function (failure) {
      list.appendChild(el("li", {
        class: "assertion-fail mono small",
        text: failure.kind + " " + (failure.target || "—") +
          (failure.value ? " = " + failure.value : "") +
          (failure.observed ? " · " + failure.observed : ""),
      }));
    });
    card.appendChild(list);
  } else if (task.verdict === "rejected" || task.verdict === "inconclusive") {
    card.appendChild(el("div", {
      class: "cell-sub assertion-fail",
      text: "验收结论：" + label("verdict", task.verdict) +
        "（verdict = " + task.verdict + "）。账本未记录可归因的产物断言，"
        + "这不是“通过”；重新派工前需要先看失败原因。",
    }));
  }
  const warnings = task.warnings || [];
  if (warnings.length) {
    card.appendChild(el("div", {
      class: "cell-sub",
      text: "警告信息（warnings，原始文本）：",
    }));
    const list = el("ul");
    warnings.forEach(function (warning) {
      list.appendChild(el("li", { class: "mono small", text: warning }));
    });
    card.appendChild(list);
  }
  card.appendChild(el("div", {
    class: "cell-sub muted",
    text: "尝试次数 " + num(task.attempt_count) + " · 账本证据 "
      + num(task.evidence_count) + " 条"
      + (task.evidence_count > (task.evidence || []).length
        ? "（仅列出前 " + (task.evidence || []).length + " 条 id）" : ""),
  }));
  return card;
}

export function renderGoalHandling() {
  const body = clear($("goalHandlingBody"));
  const data = state.handling;
  if (!data) {
    body.appendChild(el("p", { class: "placeholder", text: "正在读取目标…" }));
    return;
  }
  const goal = data.goal || {};
  $("goalHandlingTitle").textContent = "处理待人工处理的目标（Goal）" +
    (goal.goal_id ? " · " + goal.goal_id : "");
  body.appendChild(kvGrid([
    ["工作项目（Project）", (data.project_name || "—") + " · " + (data.project_id || "—")],
    ["目标 ID（Goal ID）", goal.goal_id || "—"],
    ["目标状态", label("goalStatus", goal.status) +
      (goal.status ? "（" + goal.status + "）" : "")],
    ["停止原因", data.stop_reason || "（账本未记录停止原因）"],
    ["最后一步", (data.last_action || "—") +
      (data.last_next_state ? " → " + data.last_next_state : "")],
    ["决策 / 任务计数", num(goal.decision_count) + " / " + num(goal.task_count)],
    ["预算（恢复不会扩大）", (goal.max_decisions_total === null ||
      goal.max_decisions_total === undefined
      ? "尚未盖章" : goal.max_decisions_total + " 次决策") + " · " +
      (goal.max_tasks_total === null || goal.max_tasks_total === undefined
        ? "—" : goal.max_tasks_total + " 个任务")],
    ["目标正文", goal.summary || "（空目标）"],
  ]));

  body.appendChild(el("p", {
    class: "modal-hint",
    text: "“执行状态”说明执行器（Worker）是否跑完；“验收结论”是验收器（Verifier）"
      + "依据冻结断言的独立判定。二者不是一回事：执行成功不等于验收通过。",
  }));

  const section = el("div", { class: "modal-section" }, [
    el("h3", { text: "关联工作任务与验收结果（" + num(data.linked_task_count) + " 个）" }),
  ]);
  const tasks = data.tasks || [];
  if (!tasks.length) {
    section.appendChild(el("p", {
      class: "placeholder",
      text: "这个目标还没有调度器（LD）转发的工作任务；停止可能发生在派工之前。",
    }));
  }
  tasks.forEach(function (task) {
    section.appendChild(goalHandlingTaskCard(task));
  });
  if (data.truncated) {
    section.appendChild(el("p", {
      class: "muted small",
      text: "只列出前 " + tasks.length + " 个工作任务（共 "
        + num(data.linked_task_count) + " 个）。",
    }));
  }
  body.appendChild(section);

  const resumable = goal.status === "needs_human";
  $("goalHandlingStage").hidden = !resumable;
  $("goalHandlingStage").disabled = !resumable;
  $("goalHandlingStage").dataset.goalId = goal.goal_id || "";
  if (!resumable) {
    handlingStatus("该目标当前状态为：" + label("goalStatus", goal.status)
      + "，没有可恢复的暂停状态。");
  } else {
    handlingStatus("确认停止原因与验收结论后，可暂存恢复请求；"
      + "真正恢复需要再点一次「确认恢复」。");
  }
}

export function openGoalHandling(projectId, goalId) {
  const modal = $("goalHandling");
  $("chatPanel").hidden = true;
  modal.hidden = false;
  state.handling = null;
  $("goalHandlingConfirm").hidden = true;
  $("goalHandlingConfirmText").textContent = "";
  handlingStatus("正在读取目标…");
  $("goalHandlingStage").disabled = true;
  clear($("goalHandlingBody")).appendChild(
    el("p", { class: "placeholder", text: "正在读取目标…" }));
  getJson("/api/projects/" + encodeURIComponent(projectId) +
    "/goals/" + encodeURIComponent(goalId) + "/handling")
    .then(function (payload) {
      state.handling = payload;
      renderGoalHandling();
      handlingStatus("");
    })
    .catch(function (error) {
      handlingStatus("读取失败：" + (error.message || String(error)));
    });
}

export function stageGoalResume() {
  const data = state.handling;
  if (!data) return;
  const goalId = (data.goal && data.goal.goal_id) || "";
  const projectId = data.project_id;
  if (!goalId || !projectId) return;
  $("goalHandlingStage").disabled = true;
  handlingStatus("正在暂存恢复请求…");
  chatJson("/api/chat/goal-resume", {
    method: "POST",
    body: { project_id: projectId, goal_id: goalId },
  }).then(function (turn) {
    handlingStatus("");
    $("goalHandlingStage").disabled = false;
    const confirmBox = $("goalHandlingConfirm");
    confirmBox.hidden = false;
    $("goalHandlingConfirmText").textContent =
      "将恢复目标 " + goalId + "（项目 " + projectId + "）。"
      + "只有单击下方「确认恢复」才会真正恢复；取消不会改变任何状态，"
      + "预算也不会被扩大。";
    $("goalHandlingConfirmBtn").dataset.conversationId = turn.conversation_id;
    $("goalHandlingConfirmBtn").dataset.goalId = goalId;
    state.chat.conversationId = turn.conversation_id;
    state.chat.conversationProjectId = projectId;
    state.chat.identified = { source: "bound", project_id: projectId };
    chatSaveSession();
    _hooks.loadChatConversation(turn.conversation_id).catch(function () {
      /* the panel is best-effort; the modal stays authoritative */
    });
  }).catch(function (error) {
    $("goalHandlingStage").disabled = false;
    handlingStatus("");
    _hooks.chatError(error);
    const message = (error && error.message) || String(error);
    $("goalHandlingConfirm").hidden = true;
    handlingStatus("暂存失败：" + message);
  });
}

export function confirmGoalResume() {
  const button = $("goalHandlingConfirmBtn");
  const conversationId = button.dataset.conversationId;
  const goalId = button.dataset.goalId;
  if (!conversationId) return;
  button.disabled = true;
  handlingStatus("正在确认恢复…");
  chatJson("/api/chat/messages", {
    method: "POST",
    body: {
      conversation_id: conversationId,
      project_id: (state.handling && state.handling.project_id)
        || state.chat.conversationProjectId || null,
      message: "confirm",
    },
  }).then(function (turn) {
    button.disabled = false;
    $("goalHandlingConfirm").hidden = true;
    const resumed = Boolean(turn.facts && turn.facts.resumed);
    handlingStatus(resumed
      ? ("目标 " + goalId + " 已恢复；预算未变，调度进程状态请以心跳为准。")
      : ("恢复未生效：" + (turn.answer || "LDChat 未应用该确认。")));
    if (state.chat.conversationId === conversationId) {
      _hooks.loadChatConversation(conversationId).catch(function () { /* rendered */ });
    }
    _hooks.refresh(true);
  }).catch(function (error) {
    button.disabled = false;
    handlingStatus("确认失败：" + ((error && error.message) || String(error)));
  });
}

export function cancelGoalResume() {
  const button = $("goalHandlingConfirmBtn");
  const conversationId = button.dataset.conversationId;
  button.dataset.conversationId = "";
  $("goalHandlingConfirm").hidden = true;
  if (!conversationId) {
    handlingStatus("已取消，未恢复任何目标。");
    return;
  }
  chatJson("/api/chat/messages", {
    method: "POST",
    body: {
      conversation_id: conversationId,
      project_id: (state.handling && state.handling.project_id)
        || state.chat.conversationProjectId || null,
      message: "cancel",
    },
  }).then(function (turn) {
    handlingStatus("已取消：" + (turn.answer || "未恢复任何目标。"));
    if (state.chat.conversationId === conversationId) {
      _hooks.loadChatConversation(conversationId).catch(function () { /* rendered */ });
    }
  }).catch(function () {
    handlingStatus("已取消本地确认；若暂存仍在，可在 LD Chat 中回复 cancel。");
  });
}
