/* Pure DOM, formatting, and status-pill helpers.
 *
 * Security rule: every value from the ledger enters the document via
 * `textContent` (`el()`), never `innerHTML`.  The sole `innerHTML` assignment
 * across the entire frontend is the empty-string clear in `clear()`.
 */

export const I18N = window.ACPI18N;

export const DANGER_STATES = ["failed", "lost", "dispatch_unknown", "unknown", "cancelled"];
export const WARN_STATES = ["waiting_for_approval", "needs_approval", "needs_human"];

export function el(tag, opts, children) {
  const node = document.createElement(tag);
  const options = opts || {};
  if (options.class) node.className = options.class;
  if (options.text !== undefined && options.text !== null) {
    node.textContent = String(options.text);
  }
  if (options.title) node.title = String(options.title);
  if (options.attrs) {
    Object.keys(options.attrs).forEach(function (key) {
      const value = options.attrs[key];
      if (value === null || value === undefined || value === false) return;
      node.setAttribute(key, String(value));
    });
  }
  if (options.dataset) {
    Object.keys(options.dataset).forEach(function (key) {
      const value = options.dataset[key];
      if (value === null || value === undefined) return;
      node.dataset[key] = String(value);
    });
  }
  if (options.onClick) node.addEventListener("click", options.onClick);
  (children || []).forEach(function (child) {
    if (child === null || child === undefined) return;
    node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  });
  return node;
}

export function clear(node) {
  node.innerHTML = "";
  return node;
}

export function $(id) {
  return document.getElementById(id);
}

export function fmtTime(epochSeconds) {
  if (typeof epochSeconds !== "number" || !isFinite(epochSeconds)) return "—";
  const d = new Date(epochSeconds * 1000);
  if (isNaN(d.getTime())) return "—";
  const pad = function (n) { return String(n).padStart(2, "0"); };
  return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
    " " + pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
}

export function fmtRelative(epochSeconds) {
  if (typeof epochSeconds !== "number" || !isFinite(epochSeconds)) return null;
  const delta = Math.max(0, Date.now() / 1000 - epochSeconds);
  if (delta < 60) return "刚刚";
  if (delta < 3600) return Math.floor(delta / 60) + " 分钟前";
  if (delta < 86400) return Math.floor(delta / 3600) + " 小时前";
  return Math.floor(delta / 86400) + " 天前";
}

export function num(value) {
  return typeof value === "number" ? String(value) : "0";
}

export function label(kind, value) {
  return I18N.t(kind, value);
}

export function isKnown(kind, value) {
  return I18N.translate(kind, value).known;
}

export function stateTone(value) {
  const v = String(value || "").toLowerCase();
  if (["verified", "succeeded", "completed", "active"].indexOf(v) >= 0) return "ok";
  if (DANGER_STATES.indexOf(v) >= 0 || v === "rejected") return "bad";
  if (WARN_STATES.indexOf(v) >= 0 || v === "inconclusive" || v === "waiting") return "warn";
  if (["running", "starting", "queued", "dispatching", "ready"].indexOf(v) >= 0) return "info";
  return "muted";
}

export function pill(kind, value, prefix, suffix) {
  const info = Array.isArray(kind)
    ? I18N.translateAny(kind, value)
    : kind
      ? I18N.translate(kind, value)
      : { text: (value === null || value === undefined || value === "") ? "—" : String(value),
          known: true, raw: String(value === null || value === undefined ? "" : value) };
  const text = (prefix ? prefix + "：" + info.text : info.text) + (suffix || "");
  const cls = "mono small pill pill-" + stateTone(info.raw) +
    (info.known ? "" : " pill-unknown");
  return el("span", {
    class: cls,
    text: text,
    attrs: info.raw ? { title: info.raw } : null,
  });
}

export function copyText(value) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(value).then(
      function () { return true; }, function () { return false; });
  }
  try {
    const area = document.createElement("textarea");
    area.value = value;
    area.setAttribute("readonly", "readonly");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(area);
    return Promise.resolve(ok);
  } catch (err) {
    return Promise.resolve(false);
  }
}

export function copyButton(name, value) {
  if (!value) return null;
  const button = el("button", {
    class: "copy",
    text: "复制",
    title: "复制 " + name,
    attrs: { type: "button" },
  });
  button.addEventListener("click", function (event) {
    event.stopPropagation();
    copyText(String(value)).then(function (ok) {
      button.textContent = ok ? "已复制" : "复制失败";
      setTimeout(function () { button.textContent = "复制"; }, 1400);
    });
  });
  return button;
}

export function idLine(value, prefix) {
  if (!value) return el("span", { class: "muted", text: "—" });
  return el("span", { class: "id-line" }, [
    el("code", { class: "mono small", text: value, title: (prefix || "ID") + ": " + value }),
    copyButton(prefix || "ID", value),
  ]);
}

export function kvGrid(pairs) {
  const grid = el("dl", { class: "kv-grid" });
  pairs.forEach(function (pair) {
    grid.appendChild(el("div", { class: "kv" }, [
      el("dt", { text: pair[0] }),
      el("dd", { text: pair[1] }),
    ]));
  });
  return grid;
}

export function uniqueValues(values) {
  const seen = {};
  const out = [];
  values.forEach(function (value) {
    if (value === null || value === undefined || value === "") return;
    const key = String(value);
    if (seen[key]) return;
    seen[key] = true;
    out.push(key);
  });
  return out.sort();
}

export function filterSelect(id, current, values, allLabel, onChange, kind) {
  const select = el("select", {
    class: "select",
    attrs: { id: id, "aria-label": allLabel },
  });
  values.forEach(function (value, index) {
    const isAll = index === 0 && value === "all";
    const text = isAll ? allLabel : (kind ? label(kind, value) : String(value));
    const option = el("option", {
      text: text,
      attrs: { value: String(value), title: isAll ? null : String(value) },
    });
    if (String(value) === String(current)) option.selected = true;
    select.appendChild(option);
  });
  select.addEventListener("change", function (event) { onChange(event.target.value); });
  return select;
}

export function emptyState(title, body) {
  return el("div", { class: "empty" }, [
    el("h3", { text: title }),
    el("p", { text: body }),
  ]);
}

export function loadingNode(text) {
  return el("div", { class: "loading" }, [
    el("span", { class: "spinner", attrs: { "aria-hidden": "true" } }),
    el("span", { text: text }),
  ]);
}

export function cssEscape(value) {
  if (window.CSS && window.CSS.escape) return window.CSS.escape(String(value));
  return String(value).replace(/[^a-zA-Z0-9_-]/g, "\\$&");
}

export function flash(node) {
  node.classList.add("flash");
  setTimeout(function () { node.classList.remove("flash"); }, 1600);
  node.scrollIntoView({ block: "center", behavior: "smooth" });
}
