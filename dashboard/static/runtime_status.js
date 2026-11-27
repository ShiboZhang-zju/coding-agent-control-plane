/* Honest process-heartbeat display helpers (UI1-R01/02).
 *
 * Heartbeats report process liveness ONLY — never task execution success or
 * Verifier verdict truth.
 */

import { el } from "./dom.js";

const TRUTH_TITLE = "心跳仅代表控制平面/调度进程存活，绝不作为任务成败或验收真相";

function fmtAge(ageSeconds) {
  if (typeof ageSeconds !== "number" || !isFinite(ageSeconds)) return null;
  const rounded = Math.max(0, Math.round(ageSeconds));
  return rounded + " 秒前";
}

export function formatRunnerShort(runtime) {
  if (!runtime || typeof runtime !== "object") {
    return "未知";
  }
  const status = runtime.goal_runner_status && runtime.goal_runner_status !== "unknown"
    ? runtime.goal_runner_status
    : runtime.status;
  const ageText = fmtAge(runtime.age_s);
  if (status === "alive") {
    return ageText ? "运行中（最近心跳 " + ageText + "）" : "运行中";
  }
  if (status === "stale") {
    return ageText ? "心跳已超时（最近心跳 " + ageText + "）" : "心跳已超时";
  }
  return "未知";
}

export function runtimeLivenessBadge(runtime) {
  const status = (runtime && runtime.status) || "unknown";
  const text = formatRunnerShort(runtime);
  let cls = "badge badge-readonly";
  if (status === "alive") cls = "badge";
  else if (status === "stale") cls = "badge badge-warn";
  return el("span", {
    class: cls,
    text: "运行时心跳：" + text,
    attrs: {
      id: "runtimeHeartbeatBadge",
      title: (runtime && runtime.truth_note) || TRUTH_TITLE,
    },
    dataset: { runtimeStatus: status },
  });
}
