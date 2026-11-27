/* Shared UI state and sessionStorage helpers (ES Module, zero build step). */

export const REFRESH_MS = 10000;

export const state = {
  overview: null,
  detail: null,
  selectedProjectId: null,
  autoRefresh: true,
  timer: null,
  lastRefreshAt: null,
  connection: "unknown",
  ledgerError: null,
  goalFilter: "all",
  taskFilter: "all",
  loading: false,
  health: null,
  handling: null,
  publish: { confirmToken: null, projectId: null, roots: null },
  chat: {
    enabled: false,
    token: "",
    // The project of the *conversation*, as recorded by the store.  A global
    // conversation has none, and discussing a project never changes it.
    conversationProjectId: null,
    // Which project the LD resolved for the last turn (from the server's
    // routing decision, never inferred here).
    identified: null,
    // Publication target: an explicit project-level choice.
    projectId: null,
    conversationId: null,
    conversations: [],
    messages: [],
    pendingAction: null,
    sending: false,
    publishing: false,
    registering: false,
    connected: false,
    lastIntentSource: null,
    restored: false,
    autoOpened: false,
  },
};

export function chatSaveSession() {
  try {
    if (state.chat.token) window.sessionStorage.setItem("ui1-chat-token", state.chat.token);
    // Only the *publication target* is remembered.  The conversation's own
    // project is server state and a global conversation must stay global
    // across reloads.
    if (state.chat.projectId) {
      window.sessionStorage.setItem("ui1-chat-project", state.chat.projectId);
    } else {
      window.sessionStorage.removeItem("ui1-chat-project");
    }
    if (state.chat.conversationId) {
      window.sessionStorage.setItem("ui1-chat-conversation", state.chat.conversationId);
    } else {
      window.sessionStorage.removeItem("ui1-chat-conversation");
    }
  } catch (err) { /* session storage is optional */ }
}

export function chatProjectRow(projectId) {
  const projects = (state.overview && state.overview.projects) || [];
  return projects.find(function (project) {
    return project.project_id === projectId;
  }) || null;
}

export function publishTargetKnown() {
  return Boolean(state.chat.projectId && chatProjectRow(state.chat.projectId));
}
