/* UI-1/UI-4/UI-5 LD Chat drawer, console goal publication, and project registration. */

import { state, chatSaveSession, chatProjectRow } from "./state.js";
import { chatJson } from "./api.js";
import { I18N, $, clear, el, fmtTime, label } from "./dom.js";
import { formatRunnerShort } from "./runtime_status.js";

let _hooks = {
  refresh: function () {},
};

export function configureChat(hooks) {
  _hooks = Object.assign({}, _hooks, hooks || {});
}

export function chatError(error) {
  const box = $("chatError");
  if (!error) {
    box.hidden = true;
    box.textContent = "";
    return;
  }
  box.hidden = false;
  box.textContent = (error.message || String(error)) +
    (error.code ? " (" + error.code + ")" : "");
}

export function renderChatRuntime() {
  const chat = (state.health && state.health.chat) || {};
  const runtime = (state.overview && state.overview.runtime)
    || (state.health && state.health.runtime) || null;
  const runnerLabel = formatRunnerShort(runtime);
  let text = "调度进程（Runner）：" + runnerLabel;
  if (chat.intent_model_configured === false) {
    text = "意图识别：本地确定性路由 · 调度器（LD）模型：本进程未配置 · 调度进程：" + runnerLabel;
  } else if (chat.model_local_domain_authorized === false) {
    text = "意图识别模型已配置，但本地域（local）未授权；本地消息不外发 · 调度进程：" + runnerLabel;
  } else if (chat.intent_model_configured === true) {
    text = "意图识别模型已配置并获本地域授权 · 调度进程：" + runnerLabel;
  }
  $("chatRuntimeStatus").textContent = text;
}

// ------------------------------------------------------------------ //
// publication target + two-step confirmation
// ------------------------------------------------------------------ //
export function publishStatus(text) {
  $("publishStatus").textContent = text || "";
}

export function resetPublishConfirm() {
  state.publish.confirmToken = null;
  state.publish.projectId = null;
  const box = $("publishConfirm");
  if (box) {
    box.hidden = true;
    clear(box);
  }
}

export function renderPublishNotice() {
  const notice = $("publishProjectNotice");
  if (!notice) return;
  if (state.publish.projectId && state.publish.projectId !== state.chat.projectId) {
    resetPublishConfirm();
    publishStatus("");
  }
  clear(notice);
  if (!state.chat.projectId) {
    notice.hidden = true;
    return;
  }
  const row = chatProjectRow(state.chat.projectId);
  const viewed = state.selectedProjectId;
  const identified = state.chat.identified && state.chat.identified.project_id;
  const mismatch = (viewed && viewed !== state.chat.projectId) ||
    (identified && identified !== state.chat.projectId);
  notice.hidden = !mismatch;
  if (!mismatch) return;
  const viewedRow = chatProjectRow(viewed);
  const identifiedRow = chatProjectRow(identified);
  notice.appendChild(el("strong", {
    text: "发布目标与当前查看 / 识别到的 Project 不一致：",
  }));
  if (viewed && viewed !== state.chat.projectId) {
    notice.appendChild(el("span", {
      text: "当前查看 " + (viewedRow ? viewedRow.name + " · " : "") + viewed + "。",
    }));
  }
  if (identified && identified !== state.chat.projectId) {
    notice.appendChild(el("span", {
      text: "LD 当前识别 " + (identifiedRow ? identifiedRow.name + " · " : "")
        + identified + "。",
    }));
  }
  notice.appendChild(el("span", {
    text: "发布目标是 " + (row ? row.name + " · " : "") + state.chat.projectId
      + "。确认发布对象无误，或先在「发布目标项目」中重新选择。",
  }));
}

function renderPublishTargetSummary(container, projectId) {
  const row = chatProjectRow(projectId);
  container.appendChild(el("div", {}, [
    el("span", { class: "muted", text: "将发布到 Project：" }),
    el("strong", { text: row ? row.name : "(未知 Project)" }),
  ]));
  container.appendChild(el("div", { class: "publish-target", text: projectId }));
  const root = state.publish.roots && state.publish.roots[projectId];
  container.appendChild(el("div", {
    class: "publish-target",
    text: root ? "执行仓库路径：" + root : "执行仓库路径：未知（未读取到）",
  }));
}

export function loadPublishTargets() {
  if (!state.chat.token || state.publish.roots) return Promise.resolve();
  return chatJson("/api/chat/projects").then(function (payload) {
    const roots = {};
    (payload.projects || []).forEach(function (project) {
      roots[project.project_id] = project.root;
    });
    state.publish.roots = roots;
    renderPublishNotice();
  }).catch(function () { /* the notice simply stays without a root */ });
}

export function syncChatProjects() {
  if (!state.chat.enabled) return;
  const select = $("chatProject");
  const projects = (state.overview && state.overview.projects) || [];
  const previous = state.chat.projectId;
  clear(select);
  select.appendChild(el("option", {
    text: "请选择发布目标项目…", attrs: { value: "" },
  }));
  projects.forEach(function (project) {
    const option = el("option", {
      text: project.name + " · " + project.project_id,
      attrs: { value: project.project_id },
    });
    if (project.project_id === previous) option.selected = true;
    select.appendChild(option);
  });
  if (state.chat.projectId && !projects.some(function (project) {
    return project.project_id === state.chat.projectId;
  })) {
    state.chat.projectId = null;
    resetPublishConfirm();
  }
  select.value = state.chat.projectId || "";
  renderIdentifiedProject();
  renderPublishNotice();
}

export function renderIdentifiedProject() {
  const badge = $("chatIdentifiedProject");
  if (!badge) return;
  const info = state.chat.identified;
  const bound = state.chat.conversationProjectId;
  let text = "尚未识别";
  let title = "";
  if (info && info.source === "ambiguous") {
    text = "待澄清（候选 " + (info.candidates || []).length + " 个）";
    title = (info.candidates || []).join(", ");
    badge.className = "badge badge-warn";
  } else if (info && info.project_id) {
    const row = chatProjectRow(info.project_id);
    text = (row ? row.name + " · " : "") + info.project_id;
    title = "识别依据：" + info.source;
    badge.className = "badge";
  } else if (bound) {
    const row = chatProjectRow(bound);
    text = (row ? row.name + " · " : "") + bound;
    title = "本会话绑定到此项目";
    badge.className = "badge";
  } else {
    badge.className = "badge badge-readonly";
  }
  badge.textContent = text;
  badge.title = title;
}

function renderConversationChoices() {
  const select = $("chatConversation");
  clear(select);
  select.appendChild(el("option", {
    text: "新会话（发送第一条消息后创建）",
    attrs: { value: "" },
  }));
  state.chat.conversations.forEach(function (conversation) {
    const text = conversation.conversation_id + " · " +
      conversation.message_count + " 条消息 · " + fmtTime(conversation.updated_at) +
      (conversation.requires_confirmation ? " · 待确认" : "");
    const option = el("option", {
      text: text, attrs: { value: conversation.conversation_id },
    });
    if (conversation.conversation_id === state.chat.conversationId) {
      option.selected = true;
    }
    select.appendChild(option);
  });
  select.value = state.chat.conversationId || "";
}

function renderChatMessages() {
  const box = clear($("chatMessages"));
  if (!state.chat.messages.length) {
    box.appendChild(el("p", {
      class: "placeholder",
      text: "这是一个新的全局会话。直接说你想问的项目或目标即可，例如"
        + "「现在有哪些项目？」「ACP-Development 进行到哪了？」"
        + "「在 ACP-Development 实现 greet.py」。写操作会先让你确认项目与目标。",
    }));
    return;
  }
  const lastSeq = state.chat.messages.reduce(function (best, row) {
    return Math.max(best, row.seq || 0);
  }, 0);
  state.chat.messages.forEach(function (message) {
    const intent = message.intent && message.intent.intent;
    let source = message.role ? I18N.t("chatRole", message.role) : "未知来源";
    if (intent) source += " / 意图：" + intent;
    if (message.seq === lastSeq && message.role !== "user" &&
        state.chat.lastIntentSource) {
      source += " / " + I18N.intentSource(state.chat.lastIntentSource);
    }
    box.appendChild(el("article", {
      class: "chat-message chat-message-" + (message.role || "system"),
    }, [
      el("div", { class: "chat-message-meta" }, [
        el("span", { text: source }),
        el("span", { text: fmtTime(message.created_at) }),
        message.goal_ids && message.goal_ids.length
          ? el("span", { text: "目标：" + message.goal_ids.join(", ") }) : null,
      ]),
      el("pre", { class: "chat-message-content", text: message.content }),
    ]));
  });
  box.scrollTop = box.scrollHeight;
}

function renderChatPending(conversation) {
  const pending = conversation && conversation.pending_action;
  state.chat.pendingAction = pending || null;
  const panel = $("chatConfirmation");
  panel.hidden = !pending;
  if (pending) {
    const KIND = {
      goal_resume: "恢复目标", resume_goal: "恢复目标",
      publish_goal: "发布目标", cancel: "取消操作",
    };
    const kindText = KIND[pending.kind] || (pending.kind || "操作");
    $("chatPendingLabel").textContent =
      kindText + (pending.project_id ? " · 项目 " + pending.project_id : "") +
      (pending.goal_id ? " · 目标 " + pending.goal_id : "") +
      "。确认或取消都会作为同一会话（conversation_id）的下一条消息交给调度器（LD）；"
      + "请先核对上方消息里的项目名称、项目 ID、完整目标与目标 ID。";
  }
}

function renderPublishResult(result) {
  const box = clear($("publishResult"));
  if (!result) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const rows = [
    ["目标 ID", result.goal_id],
    ["目标引用", result.goal_ref],
    ["目标状态", result.status ? label("goalStatus", result.status) : result.status],
    ["是否新建", result.created ? "新建" : "复用既有目标"],
    ["预算", (result.max_decisions_total === null ||
      result.max_decisions_total === undefined)
      ? "尚未盖章（由调度进程首次推进时盖章）"
      : result.max_decisions_total + " 次决策 / " +
        (result.max_tasks_total === null || result.max_tasks_total === undefined
          ? "—" : result.max_tasks_total) + " 个任务"],
  ];
  rows.forEach(function (pair) {
    box.appendChild(el("div", { class: "kv-line" }, [
      el("span", { class: "muted", text: pair[0] + "：" }),
      el("span", { text: pair[1] === null || pair[1] === undefined
        ? "—" : String(pair[1]) }),
    ]));
  });
  if (result.next_step_note) {
    box.appendChild(el("p", { class: "text-warn", text: result.next_step_note }));
  }
  const chain = result.forwarding_chain || [];
  if (chain.length) {
    box.appendChild(el("p", {
      class: "muted small",
      text: "后续链路（不由本页面执行）：",
    }));
    const list = el("ol", { class: "chat-publish-chain" });
    chain.forEach(function (step) { list.appendChild(el("li", { text: step })); });
    box.appendChild(list);
  }
}

// ------------------------------------------------------------------ //
// project registration (UI-5)
// ------------------------------------------------------------------ //
function registerStatus(text) {
  $("registerStatus").textContent = text || "";
}

export function suggestedProjectName(root) {
  const cleaned = root.trim().replace(/[\\/]+$/, "");
  const parts = cleaned.split(/[\\/]/);
  return parts[parts.length - 1] || "";
}

function renderRegisterResult(result) {
  const box = clear($("registerResult"));
  if (!result) { box.hidden = true; return; }
  box.hidden = false;
  const project = result.project || {};
  [
    ["项目名称", project.name],
    ["项目 ID", project.project_id],
    ["仓库路径", project.root],
    ["结果", project.created ? "新建登记" : "复用既有登记"],
  ].forEach(function (pair) {
    box.appendChild(el("div", { class: "kv-line" }, [
      el("span", { class: "muted", text: pair[0] + "：" }),
      el("span", { text: pair[1] === null || pair[1] === undefined
        ? "—" : String(pair[1]) }),
    ]));
  });
  if (result.note) {
    box.appendChild(el("p", { class: "muted small", text: result.note }));
  }
}

export function registerProject() {
  if (state.chat.registering) return;
  const root = $("registerRoot").value.trim();
  if (!root) { chatError(new Error("请填写本机仓库的绝对路径。")); return; }
  let name = $("registerName").value.trim();
  if (!name) name = suggestedProjectName(root);
  if (!name) { chatError(new Error("无法从路径推断项目名称，请手动填写。")); return; }

  state.chat.registering = true;
  $("registerBtn").disabled = true;
  registerStatus("正在校验并登记…");
  chatError(null);
  chatJson("/api/chat/project-register", {
    method: "POST",
    body: { root: root, name: name },
  }).then(function (result) {
    renderRegisterResult(result);
    $("registerRoot").value = "";
    $("registerName").value = "";
    $("registerName").dataset.autoName = "";
    registerStatus("");
    _hooks.refresh(true);
  }).catch(function (error) {
    registerStatus("");
    chatError(error);
  }).then(function () {
    state.chat.registering = false;
    $("registerBtn").disabled = false;
  });
}

// ------------------------------------------------------------------ //
// goal publication
// ------------------------------------------------------------------ //
export function publishObjective() {
  if (state.chat.publishing) return;
  if (!state.chat.projectId) {
    chatError(new Error("请先选择 Project。"));
    return;
  }
  const input = $("publishObjective");
  const objective = input.value.trim();
  if (!objective) {
    chatError(new Error("请填写目标正文。"));
    return;
  }
  const target = state.chat.projectId;
  const token = target + "\u0000" + objective;
  if (state.publish.confirmToken === token) {
    sendPublish(target, objective);
    return;
  }
  state.publish.confirmToken = token;
  state.publish.projectId = target;
  const box = clear($("publishConfirm"));
  box.hidden = false;
  renderPublishTargetSummary(box, target);
  box.appendChild(el("div", {
    class: "muted small",
    text: "发布只会创建或复用一个工作目标；不会提交工作任务、不会授予预算，"
      + "也不会修改任何已有目标状态。",
  }));
  box.appendChild(el("div", { class: "actions" }, [
    el("button", {
      class: "btn btn-ghost btn-small",
      attrs: { type: "button" },
      text: "取消",
      onClick: function () {
        resetPublishConfirm();
        publishStatus("");
      },
    }),
    el("button", {
      class: "btn btn-primary btn-small",
      attrs: { type: "button", id: "publishConfirmBtn" },
      text: "确认发布到此项目",
      onClick: function () { sendPublish(target, objective); },
    }),
  ]));
  publishStatus("已选择发布目标，等待确认。");
}

function sendPublish(projectId, objective) {
  if (state.publish.projectId !== projectId ||
      state.publish.confirmToken !== projectId + "\u0000" + objective) {
    resetPublishConfirm();
    publishStatus("");
    chatError(new Error("发布目标已变化，请重新确认。"));
    return;
  }
  resetPublishConfirm();
  state.chat.publishing = true;
  chatError(null);
  publishStatus("正在提交 Goal…");
  renderChatConnection();
  chatJson("/api/chat/publish", {
    method: "POST",
    body: { project_id: projectId, objective: objective },
  }).then(function (result) {
    publishStatus("");
    renderPublishResult(result);
    $("publishObjective").value = "";
    _hooks.refresh(true);
  }).catch(function (error) {
    publishStatus("");
    chatError(error);
  }).then(function () {
    state.chat.publishing = false;
    renderChatConnection();
  });
}

// ------------------------------------------------------------------ //
// chat connection & turns
// ------------------------------------------------------------------ //
export function renderChatConnection() {
  $("chatAuthBox").hidden = state.chat.connected;
  $("chatControls").hidden = !state.chat.connected;
  $("publishBox").hidden = !state.chat.connected;
  $("projectRegister").hidden = !state.chat.connected;
  $("publishBtn").disabled = state.chat.publishing || !state.chat.projectId;
  $("chatComposer").hidden = !state.chat.connected;
  $("chatConversationId").textContent = state.chat.conversationId
    ? "会话 ID：" + state.chat.conversationId
    : "尚未创建会话";
  $("chatSend").disabled = state.chat.sending;
  $("chatConfirm").disabled = state.chat.sending;
  $("chatCancel").disabled = state.chat.sending;
  $("chatSendStatus").textContent = state.chat.sending ? "调度器（LD）正在处理…" : "";
  const bound = state.chat.conversationProjectId;
  $("chatGlobalHint").hidden = Boolean(bound);
  if (bound) {
    $("chatGlobalHint").textContent =
      "本会话绑定到项目 " + bound + "，不能在此切换到其他项目；"
      + "需要跨项目讨论请新建会话（全局会话）。";
  }
  renderConversationChoices();
  renderChatMessages();
  renderChatRuntime();
  renderIdentifiedProject();
  renderPublishNotice();
}

export function newChatConversation() {
  state.chat.conversationId = null;
  state.chat.messages = [];
  state.chat.pendingAction = null;
  state.chat.lastIntentSource = null;
  state.chat.conversationProjectId = null;
  state.chat.identified = null;
  chatSaveSession();
  renderChatPending(null);
  renderChatConnection();
  $("chatInput").focus();
}

export function loadChatConversation(conversationId) {
  if (!conversationId) {
    newChatConversation();
    return Promise.resolve();
  }
  chatError(null);
  return chatJson("/api/chat/conversations/" + encodeURIComponent(conversationId))
    .then(function (payload) {
      const conversation = payload.conversation;
      state.chat.conversationId = conversation.conversation_id;
      state.chat.conversationProjectId = conversation.project_id || null;
      state.chat.messages = payload.messages || [];
      state.chat.lastIntentSource = null;
      renderChatPending(conversation);
      chatSaveSession();
      renderChatConnection();
    }).catch(function (error) {
      chatError(error);
      if (error.status === 404) newChatConversation();
      throw error;
    });
}

export function loadChatConversations(restoreConversation) {
  const url = "/api/chat/conversations?limit=100";
  return chatJson(url).then(function (payload) {
    state.chat.connected = true;
    state.chat.conversations = payload.conversations || [];
    renderConversationChoices();
    if (restoreConversation && state.chat.conversations.some(function (item) {
      return item.conversation_id === restoreConversation;
    })) {
      return loadChatConversation(restoreConversation);
    }
    if (state.chat.conversationId && !state.chat.conversations.some(function (item) {
      return item.conversation_id === state.chat.conversationId;
    })) {
      newChatConversation();
    }
    renderChatConnection();
    return null;
  }).catch(function (error) {
    state.chat.connected = false;
    renderChatConnection();
    chatError(error);
    throw error;
  });
}

export function connectChat() {
  const token = $("chatToken").value.trim();
  if (!token) {
    chatError(new Error("请输入本地操作员 Token。"));
    return;
  }
  state.chat.token = token;
  chatSaveSession();
  loadChatConversations(state.chat.conversationId).catch(function () { /* rendered */ });
}

export function sendChatMessage(explicitMessage) {
  if (state.chat.sending) return;
  const input = $("chatInput");
  const message = explicitMessage === undefined ? input.value.trim() : explicitMessage;
  if (!message) return;
  state.chat.sending = true;
  chatError(null);
  renderChatConnection();
  const bound = state.chat.conversationProjectId;
  chatJson("/api/chat/messages", {
    method: "POST",
    body: {
      conversation_id: state.chat.conversationId,
      project_id: bound || null,
      message: message,
    },
  }).then(function (turn) {
    state.chat.conversationId = turn.conversation_id;
    state.chat.lastIntentSource = turn.intent_source;
    state.chat.identified = turn.project_routing || null;
    if (explicitMessage === undefined) input.value = "";
    chatSaveSession();
    return loadChatConversation(turn.conversation_id).then(function () {
      state.chat.lastIntentSource = turn.intent_source;
      state.chat.identified = turn.project_routing || state.chat.identified;
      renderChatConnection();
      return loadChatConversations(turn.conversation_id);
    });
  }).then(function () {
    _hooks.refresh(true);
  }).catch(function (error) {
    chatError(error);
  }).then(function () {
    state.chat.sending = false;
    renderChatConnection();
  });
}

export function restoreChatState() {
  if (!state.chat.enabled) return;
  try {
    state.chat.token = window.sessionStorage.getItem("ui1-chat-token") || "";
    state.chat.projectId = window.sessionStorage.getItem("ui1-chat-project") || null;
    state.chat.conversationId =
      window.sessionStorage.getItem("ui1-chat-conversation") || null;
  } catch (err) { /* ignore */ }
  $("chatToken").value = state.chat.token;
  syncChatProjects();
  if (state.chat.token) {
    loadPublishTargets();
    loadChatConversations(state.chat.conversationId).catch(function () { /* rendered */ });
  }
}

export function openChatAsDefaultEntry() {
  if (!state.chat.enabled) return;
  $("chatPanel").hidden = false;
  renderChatConnection();
  if (state.chat.connected) $("chatInput").focus();
  else $("chatToken").focus();
}

export function configureChatFromHealth(health) {
  state.health = health;
  state.chat.enabled = Boolean(health && health.chat_enabled);
  $("chatToggle").hidden = !state.chat.enabled;
  if (state.chat.enabled) {
    $("modeBadge").textContent = "全局调度对话";
    $("modeBadge").className = "badge";
    $("modeBadge").title = "页面查询仍为只读；仅 LD 对话端点可写";
    $("modeSubtitle").textContent = "项目驾驶舱 · 全局调度对话（LD）";
    $("chatToggle").textContent = "全局调度对话（LD）";
  } else {
    $("modeBadge").textContent = "只读";
    $("modeBadge").className = "badge badge-readonly";
    $("modeSubtitle").textContent = "只读项目驾驶舱（UI-0）";
  }
  renderChatRuntime();
  if (state.chat.enabled && state.overview && !state.chat.restored) {
    state.chat.restored = true;
    restoreChatState();
  }
  if (state.chat.token) loadPublishTargets();
  if (state.chat.enabled && !state.chat.autoOpened) {
    state.chat.autoOpened = true;
    openChatAsDefaultEntry();
  }
}
