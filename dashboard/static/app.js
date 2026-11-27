/* UI-0/UI-1..UI-5 dashboard entrypoint — native ES Modules, zero build step.
 *
 * Security rule: every ledger value is inserted via `textContent` (`dom.js`),
 * never `innerHTML`.  Data rule: this frontend never computes project state;
 * it renders what `/api/overview`, `/api/projects/{id}`, and `/api/health`
 * return.
 */

import { REFRESH_MS, state, chatSaveSession } from "./state.js";
import { getJson } from "./api.js";
import { I18N, $, clear, el, emptyState, fmtTime, loadingNode, num } from "./dom.js";
import {
  configureProjects,
  focusTask,
  renderDetail,
  renderNav,
  renderOverview,
  renderSummary,
} from "./projects.js";
import {
  cancelGoalResume,
  closeGoalHandling,
  configureHandling,
  confirmGoalResume,
  openGoalHandling,
  stageGoalResume,
} from "./handling_modal.js";
import {
  chatError,
  configureChat,
  configureChatFromHealth,
  connectChat,
  loadChatConversation,
  loadPublishTargets,
  newChatConversation,
  publishObjective,
  publishStatus,
  registerProject,
  renderChatConnection,
  renderChatRuntime,
  renderIdentifiedProject,
  renderPublishNotice,
  resetPublishConfirm,
  restoreChatState,
  sendChatMessage,
  suggestedProjectName,
  syncChatProjects,
} from "./chat.js";

// ------------------------------------------------------------------ //
// view state & banners
// ------------------------------------------------------------------ //
function setViewState(node) {
  const box = clear($("viewState"));
  if (node) box.appendChild(node);
}

function banner(text, tone, detail) {
  const node = $("connectionBanner");
  node.className = "banner" + (tone ? " banner-" + tone : "");
  clear(node);
  node.appendChild(el("strong", { text: text }));
  if (detail) node.appendChild(el("span", { text: " " + detail }));
  node.appendChild(el("button", {
    class: "btn btn-ghost btn-small",
    attrs: { type: "button" },
    text: "重试",
    onClick: function () { refresh(true); },
  }));
}

function hideBanner() {
  const node = $("connectionBanner");
  node.className = "banner banner-hidden";
  clear(node);
}

function ledgerErrorCard(code, message) {
  const hints = {
    ledger_missing: "账本文件不存在。本页面不会创建账本——请检查 --ledger 参数，或先用运行时/命令行生成一个。",
    ledger_unreadable: "账本无法读取：可能已损坏、被其他进程独占，或不是 SQLite 数据库。",
    schema_incompatible: "账本结构（Schema）与当前 Dashboard 不兼容：缺少必要的表，可能由不同版本写入。",
    ledger_busy: "数据库当前被写入方锁定，稍后会自动重试。",
  };
  return el("div", { class: "empty empty-error" }, [
    el("h3", { text: "账本读取失败" }),
    el("p", { text: message }),
    el("p", { class: "muted", text: hints[code] || "未知错误。" }),
    el("p", { class: "mono small muted", text: "error code: " + code }),
  ]);
}

// ------------------------------------------------------------------ //
// data flow
// ------------------------------------------------------------------ //
function refresh(force) {
  if (state.loading) return;
  state.loading = true;
  hideBanner();
  if (!state.overview) setViewState(loadingNode("正在读取账本…"));

  const overviewPromise = getJson("/api/overview");
  const detailPromise = state.selectedProjectId
    ? getJson("/api/projects/" + encodeURIComponent(state.selectedProjectId))
    : Promise.resolve(null);

  Promise.all([overviewPromise, detailPromise]).then(function (results) {
    state.overview = results[0];
    state.detail = results[1];
    state.connection = "ok";
    state.ledgerError = null;
    state.lastRefreshAt = new Date();
    setViewState(null);
    renderAll();
    updateFooter();
  }).catch(function (error) {
    handleFailure(error);
  }).then(function () {
    state.loading = false;
    if (force) updateFooter();
  });
}

function handleFailure(error) {
  const code = error.code || "";
  if (code === "project_not_found") {
    state.selectedProjectId = null;
    state.detail = null;
    banner("所选项目已不存在", "warn", "已回到总览。");
    state.loading = false;
    refresh(true);
    return;
  }
  if (["ledger_missing", "ledger_unreadable", "schema_incompatible",
       "ledger_busy"].indexOf(code) >= 0) {
    state.connection = "ledger-error";
    state.ledgerError = { code: code, message: error.message };
    state.overview = null;
    state.detail = null;
    renderSummary();
    renderNav();
    $("detailView").hidden = true;
    $("overviewView").hidden = false;
    clear($("overviewView"));
    banner("账本（Ledger）读取失败：" + error.message, "bad", "（" + code + "）");
    setViewState(ledgerErrorCard(code, error.message));
    updateFooter();
    return;
  }
  state.connection = "api-down";
  banner("接口（API）连接中断", "bad", error.message || "无法访问本地 Dashboard 服务。");
  if (!state.overview) {
    setViewState(emptyState("无法连接 Dashboard 服务",
      "请确认 dashboard_server.py 仍在运行，并检查终端日志。已保留上一次成功加载的数据。"));
  }
  updateFooter();
}

function renderAll() {
  renderSummary();
  renderNav();
  if (state.selectedProjectId) {
    $("overviewView").hidden = true;
    $("detailView").hidden = false;
    renderDetail();
  } else {
    $("detailView").hidden = true;
    $("overviewView").hidden = false;
    renderOverview();
  }
  if (state.chat.enabled) {
    syncChatProjects();
    if (!state.chat.restored) {
      state.chat.restored = true;
      restoreChatState();
    }
    renderChatRuntime();
    renderPublishNotice();
  }
}

function updateFooter() {
  $("lastRefresh").textContent = state.lastRefreshAt
    ? "刷新于 " + fmtTime(state.lastRefreshAt.getTime() / 1000)
    : "尚未刷新";
  if (state.connection === "ok" && state.overview) {
    const ledger = state.overview.ledger || {};
    $("ledgerInfo").textContent = "账本可读 · " + num(ledger.projects) + " 个项目" +
      (ledger.has_goals_table ? "" : " · 无目标表");
  } else if (state.connection === "api-down") {
    $("ledgerInfo").textContent = "接口不可达";
  } else if (state.connection === "ledger-error" && state.ledgerError) {
    $("ledgerInfo").textContent = "账本错误：" + state.ledgerError.code;
  } else {
    $("ledgerInfo").textContent = "—";
  }
}

// ------------------------------------------------------------------ //
// selection / hash routing
// ------------------------------------------------------------------ //
function writeHash(projectId) {
  if (!window.history || !window.history.replaceState) return;
  const hash = projectId ? "#project=" + encodeURIComponent(projectId) : "#";
  window.history.replaceState(null, "", hash);
}

function readHash() {
  const hash = window.location.hash || "";
  const match = /^#project=([^&]+)$/.exec(hash);
  return match ? decodeURIComponent(match[1]) : null;
}

function selectProject(projectId) {
  state.selectedProjectId = projectId || null;
  state.detail = null;
  state.goalFilter = "all";
  state.taskFilter = "all";
  writeHash(state.selectedProjectId);
  renderPublishNotice();
  if (projectId) setViewState(loadingNode("正在加载项目详情…"));
  refresh(true);
}

// ------------------------------------------------------------------ //
// timer + theme
// ------------------------------------------------------------------ //
function startTimer() {
  stopTimer();
  if (!state.autoRefresh) return;
  state.timer = setInterval(function () {
    if (document.hidden) return;
    refresh(false);
  }, REFRESH_MS);
}

function stopTimer() {
  if (state.timer) clearInterval(state.timer);
  state.timer = null;
}

function applyTheme(mode) {
  document.documentElement.setAttribute("data-theme", mode);
  try { window.localStorage.setItem("ui0-theme", mode); } catch (err) { /* ignore */ }
}

function cycleTheme() {
  const current = document.documentElement.getAttribute("data-theme") || "auto";
  const next = current === "auto" ? "dark" : current === "dark" ? "light" : "auto";
  applyTheme(next);
  $("themeBtn").textContent = "主题：" + I18N.theme(next);
  $("themeBtn").title = "当前主题：" + I18N.theme(next) + "（点击切换）";
}

// ------------------------------------------------------------------ //
// bootstrap
// ------------------------------------------------------------------ //
function init() {
  configureProjects({ selectProject, openGoalHandling });
  configureHandling({ refresh, focusTask, chatError, loadChatConversation });
  configureChat({ refresh });

  let saved = null;
  try { saved = window.localStorage.getItem("ui0-theme"); } catch (err) { saved = null; }
  applyTheme(saved || "auto");

  $("refreshBtn").addEventListener("click", function () { refresh(true); });
  $("themeBtn").addEventListener("click", cycleTheme);
  $("autoRefresh").addEventListener("change", function (event) {
    state.autoRefresh = event.target.checked;
    if (state.autoRefresh) startTimer(); else stopTimer();
  });

  $("chatToggle").addEventListener("click", function () {
    $("chatPanel").hidden = false;
    renderChatConnection();
    if (state.chat.connected) $("chatInput").focus();
    else $("chatToken").focus();
  });
  $("chatClose").addEventListener("click", function () {
    $("chatPanel").hidden = true;
  });
  $("chatConnect").addEventListener("click", connectChat);
  $("publishBtn").addEventListener("click", publishObjective);
  $("publishObjective").addEventListener("keydown", function (event) {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      publishObjective();
    }
  });
  $("chatToken").addEventListener("keydown", function (event) {
    if (event.key === "Enter") connectChat();
  });
  $("registerBtn").addEventListener("click", registerProject);
  ["registerRoot", "registerName"].forEach(function (id) {
    $(id).addEventListener("keydown", function (event) {
      if (event.key === "Enter") {
        event.preventDefault();
        registerProject();
      }
    });
  });
  $("registerRoot").addEventListener("input", function () {
    const nameInput = $("registerName");
    if (!nameInput.value.trim() || nameInput.dataset.autoName === "1") {
      nameInput.value = suggestedProjectName($("registerRoot").value);
      nameInput.dataset.autoName = "1";
    }
  });
  $("registerName").addEventListener("input", function () {
    $("registerName").dataset.autoName = "";
  });
  $("chatProject").addEventListener("change", function (event) {
    state.chat.projectId = event.target.value || null;
    resetPublishConfirm();
    publishStatus("");
    chatSaveSession();
    $("publishBtn").disabled = state.chat.publishing || !state.chat.projectId;
    renderIdentifiedProject();
    renderPublishNotice();
    loadPublishTargets();
  });

  $("goalHandlingClose").addEventListener("click", closeGoalHandling);
  $("goalHandlingStage").addEventListener("click", stageGoalResume);
  $("goalHandlingConfirmBtn").addEventListener("click", confirmGoalResume);
  $("goalHandlingCancelBtn").addEventListener("click", cancelGoalResume);
  $("goalHandling").addEventListener("click", function (event) {
    if (event.target === $("goalHandling")) closeGoalHandling();
  });
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && !$("goalHandling").hidden) closeGoalHandling();
  });
  $("chatConversation").addEventListener("change", function (event) {
    loadChatConversation(event.target.value || null).catch(function () { /* rendered */ });
  });
  $("chatNew").addEventListener("click", newChatConversation);
  $("chatSend").addEventListener("click", function () { sendChatMessage(); });
  $("chatConfirm").addEventListener("click", function () { sendChatMessage("confirm"); });
  $("chatCancel").addEventListener("click", function () { sendChatMessage("cancel"); });
  $("chatInput").addEventListener("keydown", function (event) {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      sendChatMessage();
    }
  });

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && state.autoRefresh) refresh(false);
  });

  window.addEventListener("hashchange", function () {
    const wanted = readHash();
    if (wanted !== state.selectedProjectId) {
      state.selectedProjectId = wanted;
      state.detail = null;
      refresh(true);
    }
  });

  const fromHash = readHash();
  if (fromHash) state.selectedProjectId = fromHash;

  getJson("/api/health").then(configureChatFromHealth).catch(function () {
    configureChatFromHealth({ chat_enabled: false });
  });
  refresh(true);
  startTimer();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
