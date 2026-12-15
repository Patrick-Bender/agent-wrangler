"use strict";

// ---- state ------------------------------------------------------------------

const agents = new Map();       // id -> agent record from the server
const terms = new Map();        // id -> {term, fit, ws, el, ready, dead}
let config = { default_cwd: "", harnesses: [], recent_cwds: [] };
let current = null;             // id of the agent shown full-screen, or null
let order = [];                 // tile order on screen, for number keys

const NEEDS = new Set(["waiting", "permission", "idle", "exited"]);
const STATUS_LABEL = {
  starting: "Starting", idle: "Ready", working: "Working",
  waiting: "Your turn", permission: "Needs permission", exited: "Stopped",
};

const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new Error((await res.text()) || res.statusText);
  return res.json();
}

function ago(ts) {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return `${Math.floor(s)}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
}

function base(path) { return (path || "").replace(/\/+$/, "").split("/").pop() || path; }
function displayName(a) { return a.name || base(a.cwd) || a.id; }

// ---- board --------------------------------------------------------------------

function sortNeeds(a, b) {
  const rank = (x) => (x.status === "permission" ? 0 : x.status === "exited" ? 2 : 1);
  return rank(a) - rank(b) || b.status_since - a.status_since;
}

function tileHTML(a, key) {
  let body;
  if (a.status === "permission") {
    body = `<div class="tile-body activity warn">${esc(a.activity || "Waiting for permission")}</div>`;
  } else if (a.status === "working" || a.status === "starting") {
    body = `<div class="tile-body activity">${esc(a.activity || (a.status === "starting" ? "Starting…" : "Working…"))}</div>`;
  } else if (a.status === "exited") {
    body = `<div class="tile-body muted">${esc(a.activity || "Stopped")}${a.last_message ? "\n\n" + esc(a.last_message) : ""}</div>`;
  } else if (a.last_message) {
    body = `<div class="tile-body">${esc(a.last_message)}</div>`;
  } else {
    body = `<div class="tile-body muted">${esc(a.activity || "Ready for a prompt")}</div>`;
  }
  const actions = a.status === "exited"
    ? `<div class="tile-actions">${a.resumable ? `<button class="small" data-action="resume">Resume</button>` : ""}<button class="small ghost danger" data-action="remove">Remove</button></div>`
    : "";
  return `
    <div class="tile ${a.status}${a.unread ? " unread" : ""}" data-id="${a.id}">
      <div class="tile-head">
        <span class="dot ${a.status}" title="${esc(STATUS_LABEL[a.status] || a.status)}"></span>
        <span class="tile-name" title="${esc(displayName(a))}">${esc(displayName(a))}</span>
        <span class="tile-time" title="In this state for">${ago(a.status_since)}</span>
        ${key ? `<span class="tile-key" title="Press ${key} to open">${key}</span>` : ""}
      </div>
      <div class="tile-cwd" title="${esc(a.cwd)}">&lrm;${esc(a.cwd)}&lrm;</div>
      ${body}
      ${a.last_prompt ? `<div class="tile-prompt" title="${esc(a.last_prompt)}"><b>You:</b> ${esc(a.last_prompt)}</div>` : ""}
      ${actions}
    </div>`;
}

function render() {
  const all = [...agents.values()];
  const needs = all.filter((a) => NEEDS.has(a.status)).sort(sortNeeds);
  const working = all.filter((a) => !NEEDS.has(a.status)).sort((a, b) => a.created_at - b.created_at);
  order = [...needs, ...working].map((a) => a.id);
  const keyOf = (id) => { const i = order.indexOf(id); return i < 9 ? String(i + 1) : ""; };

  $("#tiles-needs").innerHTML = needs.length
    ? needs.map((a) => tileHTML(a, keyOf(a.id))).join("")
    : `<div class="empty">Nothing needs you right now.</div>`;
  $("#tiles-working").innerHTML = working.length
    ? working.map((a) => tileHTML(a, keyOf(a.id))).join("")
    : `<div class="empty">No agents working. Start one with <b>+ New agent</b> (N) or <b>Import session</b> (I).</div>`;

  const live = needs.filter((a) => a.status !== "exited").length;
  $("#count-needs").textContent = live;
  $("#count-needs").classList.toggle("nonzero", live > 0);
  $("#count-working").textContent = working.length;
  $("#resume-all").hidden = !needs.some((a) => a.status === "exited" && a.resumable);
  document.title = live ? `(${live}) Agent Wrangler` : "Agent Wrangler";
  if (current) renderTermBar();
}

function onTileClick(e) {
  const tile = e.target.closest(".tile");
  if (!tile) return;
  const id = tile.dataset.id;
  const action = e.target.closest("[data-action]")?.dataset.action;
  if (action === "resume") return void api("POST", `/api/agents/${id}/resume`).catch(alertErr);
  if (action === "remove") return void removeAgent(id);
  openTerm(id);
}
$("#tiles-needs").addEventListener("click", onTileClick);
$("#tiles-working").addEventListener("click", onTileClick);

$("#resume-all").addEventListener("click", () => {
  for (const a of agents.values()) {
    if (a.status === "exited" && a.resumable) api("POST", `/api/agents/${a.id}/resume`).catch(alertErr);
  }
});

function alertErr(err) { alert(err.message || String(err)); }

async function removeAgent(id) {
  const a = agents.get(id);
  if (a && a.running && !confirm(`Stop and remove "${displayName(a)}"?`)) return;
  await api("DELETE", `/api/agents/${id}`).catch(alertErr);
}

// ---- notifications ----------------------------------------------------------------

// Native notification when an agent needs you and you're looking elsewhere.
function maybeNotify(prev, next) {
  if (!prev || prev.status === next.status || document.hasFocus()) return;
  if (next.status !== "waiting" && next.status !== "permission") return;
  api("POST", "/api/notify", {
    title: `${displayName(next)}: ${STATUS_LABEL[next.status]}`,
    body: next.status === "permission" ? next.activity : (next.last_message || "").slice(0, 200),
  }).catch(() => {});
}

// ---- clipboard ------------------------------------------------------------------------

function copyText(text) {
  if (navigator.clipboard?.writeText) return navigator.clipboard.writeText(text).catch(() => legacyCopy(text));
  legacyCopy(text);
}

function legacyCopy(text) {
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand("copy"); } finally { ta.remove(); }
}

// ---- event stream ---------------------------------------------------------------

function connectEvents(delay = 500) {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/events`);
  ws.onopen = () => { $("#conn").hidden = true; delay = 500; };
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "agents") {
      agents.clear();
      for (const a of msg.agents) agents.set(a.id, a);
    } else if (msg.type === "agent") {
      const prev = agents.get(msg.agent.id);
      agents.set(msg.agent.id, msg.agent);
      maybeNotify(prev, msg.agent);
      if (current === msg.agent.id && msg.agent.unread && document.hasFocus()) {
        api("POST", `/api/agents/${current}/seen`).catch(() => {});
      }
    } else if (msg.type === "removed") {
      agents.delete(msg.id);
      dropTerm(msg.id);
      if (current === msg.id) closeTerm();
    }
    render();
  };
  ws.onclose = () => {
    $("#conn").hidden = false;
    setTimeout(() => connectEvents(Math.min(delay * 2, 5000)), delay);
  };
}

// ---- terminal view ----------------------------------------------------------------

const THEME = {
  background: "#101014", foreground: "#e6e6ea", cursor: "#e6e6ea", selectionBackground: "#3a3d4d",
  black: "#1e1e24", red: "#ef6b6b", green: "#5cc28a", yellow: "#f0b44c", blue: "#6aa6ff",
  magenta: "#c792ea", cyan: "#5ccfe6", white: "#d0d0d8", brightBlack: "#6d6d78", brightRed: "#ff8c8c",
  brightGreen: "#7ee0a6", brightYellow: "#ffd27a", brightBlue: "#94c0ff", brightMagenta: "#ddb3ff",
  brightCyan: "#8ae4f2", brightWhite: "#ffffff",
};

function makeTerm(id) {
  const el = document.createElement("div");
  el.className = "term";
  el.hidden = true;
  $("#termhost").appendChild(el);

  const term = new Terminal({
    fontFamily: 'ui-monospace, "SF Mono", Menlo, "JetBrains Mono", "DejaVu Sans Mono", monospace',
    fontSize: 13,
    scrollback: 20000,
    allowProposedApi: true,
    macOptionIsMeta: true,
    theme: THEME,
  });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  // Links open in your normal browser, not inside the app.
  term.loadAddon(new WebLinksAddon.WebLinksAddon((e, url) => {
    if (e.button === 0) api("POST", "/api/open-url", { url }).catch(() => {});
  }));
  const uni = new Unicode11Addon.Unicode11Addon();
  term.loadAddon(uni);
  term.unicode.activeVersion = "11";
  term.open(el);

  const entry = { term, fit, el, ws: null, ready: false, dead: false };
  const send = (obj) => { if (entry.ws?.readyState === WebSocket.OPEN) entry.ws.send(JSON.stringify(obj)); };
  entry.send = send;

  term.attachCustomKeyEventHandler((e) => {
    if (e.type !== "keydown") return true;
    if (e.ctrlKey && !e.shiftKey && !e.altKey && e.code === "BracketRight") { e.preventDefault(); closeTerm(); return false; }
    if (e.altKey && !e.ctrlKey && e.code === "BracketRight") { e.preventDefault(); nextWaiting(); return false; }
    if (e.ctrlKey && e.shiftKey && e.code === "KeyC") {
      const sel = term.getSelection();
      if (sel) copyText(sel);
      e.preventDefault();
      return false;
    }
    if (e.ctrlKey && e.shiftKey && e.code === "KeyV" && navigator.clipboard?.readText) {
      navigator.clipboard.readText().then((t) => t && term.paste(t)).catch(() => {});
      e.preventDefault();
      return false;
    }
    // Shift+Enter: newline in Claude Code's prompt instead of submitting.
    if (e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey && e.key === "Enter") {
      send({ t: "i", d: "\x1b\r" });
      e.preventDefault();
      return false;
    }
    return true;
  });
  // Until the replay is processed, the terminal's automatic answers to old
  // queries inside it (cursor position, device attributes…) must not reach the app.
  term.onData((d) => { if (entry.ready) send({ t: "i", d }); });
  term.onBinary((d) => { if (entry.ready) send({ t: "i", d }); });
  term.onResize(({ cols, rows }) => send({ t: "r", cols, rows }));

  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/agents/${id}/term`);
  ws.binaryType = "arraybuffer";
  entry.ws = ws;
  ws.onmessage = (ev) => {
    if (typeof ev.data === "string") {
      if (JSON.parse(ev.data).t === "ready") {
        term.write("", () => {
          entry.ready = true;
          fitTerm(entry);
          send({ t: "r", cols: term.cols, rows: term.rows, redraw: true });
        });
      }
      return;
    }
    term.write(new Uint8Array(ev.data));
  };
  ws.onclose = () => {
    entry.dead = true;
    if (current === id && agents.has(id)) {
      term.write("\r\n\x1b[2m[disconnected from Agent Wrangler: reconnecting…]\x1b[0m\r\n");
      setTimeout(() => { if (current === id && agents.has(id)) { dropTerm(id); showTerm(id); } }, 1500);
    }
  };
  return entry;
}

function fitTerm(entry) {
  try { entry.fit.fit(); } catch { /* not visible yet */ }
}

function dropTerm(id) {
  const entry = terms.get(id);
  if (!entry) return;
  terms.delete(id);
  try { entry.ws?.close(); } catch {}
  entry.term.dispose();
  entry.el.remove();
}

function showTerm(id) {
  let entry = terms.get(id);
  if (entry?.dead) { dropTerm(id); entry = null; }
  if (!entry) { entry = makeTerm(id); terms.set(id, entry); }
  for (const [otherId, other] of terms) other.el.hidden = otherId !== id;
  requestAnimationFrame(() => {
    fitTerm(entry);
    if (entry.ready) entry.send({ t: "r", cols: entry.term.cols, rows: entry.term.rows });
    entry.term.focus();
  });
}

function openTerm(id) {
  if (!agents.has(id)) return;
  current = id;
  $("#termview").hidden = false;
  showTerm(id);
  renderTermBar();
  api("POST", `/api/agents/${id}/seen`).catch(() => {});
}

function closeTerm() {
  current = null;
  $("#termview").hidden = true;
  for (const entry of terms.values()) entry.el.hidden = true;
  render();
}

function nextWaiting() {
  const needs = [...agents.values()]
    .filter((a) => a.status === "waiting" || a.status === "permission" || a.status === "idle")
    .sort(sortNeeds);
  const next = needs.find((a) => a.id !== current && a.unread) || needs.find((a) => a.id !== current);
  if (next) openTerm(next.id);
}

function renderTermBar() {
  const a = agents.get(current);
  if (!a) return;
  $("#term-dot").className = `dot ${a.status}`;
  $("#term-name").textContent = displayName(a);
  $("#term-status").className = `pill ${a.status}`;
  $("#term-status").textContent = STATUS_LABEL[a.status] || a.status;
  $("#term-cwd").textContent = a.cwd;
  $("#term-cwd").title = a.cwd;
  $("#interrupt-btn").hidden = !a.running;
  $("#kill-btn").hidden = !a.running;
  $("#resume-btn").hidden = a.running || !a.resumable;
  const others = [...agents.values()].some((x) => x.id !== current && ["waiting", "permission", "idle"].includes(x.status));
  $("#next-btn").disabled = !others;
}

$("#back-btn").onclick = closeTerm;
$("#next-btn").onclick = nextWaiting;
$("#interrupt-btn").onclick = () => { api("POST", `/api/agents/${current}/interrupt`).catch(alertErr); terms.get(current)?.term.focus(); };
$("#kill-btn").onclick = () => {
  const a = agents.get(current);
  if (confirm(`Kill "${displayName(a)}"? You can resume it afterwards.`)) api("POST", `/api/agents/${current}/kill`).catch(alertErr);
};
$("#resume-btn").onclick = () => { api("POST", `/api/agents/${current}/resume`).then(() => terms.get(current)?.term.focus()).catch(alertErr); };
$("#remove-btn").onclick = () => removeAgent(current);
$("#term-name").onclick = () => {
  const a = agents.get(current);
  const name = prompt("Rename agent", a.name || "");
  if (name !== null) api("POST", `/api/agents/${current}/rename`, { name }).catch(alertErr);
};

let sizeTimer;
window.addEventListener("resize", () => {
  if (current && terms.has(current)) fitTerm(terms.get(current));
  clearTimeout(sizeTimer);  // remembered for the next launch
  sizeTimer = setTimeout(() => api("POST", "/api/window-size", { width: innerWidth, height: innerHeight }).catch(() => {}), 500);
});
window.addEventListener("focus", () => {
  if (current && agents.get(current)?.unread) api("POST", `/api/agents/${current}/seen`).catch(() => {});
});

// ---- new agent dialog ---------------------------------------------------------------

const newDlg = $("#new-dlg");
const newForm = $("#new-form");

function openNewDialog() {
  newForm.reset();
  $("#new-error").textContent = "";
  newForm.cwd.value = config.recent_cwds[0] || config.default_cwd;
  $("#cwd-list").innerHTML = [config.default_cwd, ...config.recent_cwds]
    .filter((v, i, arr) => v && arr.indexOf(v) === i)
    .map((c) => `<option value="${esc(c)}">`).join("");
  const sel = newForm.harness;
  sel.innerHTML = config.harnesses.map((h) => `<option value="${h.id}">${esc(h.name)}${h.available ? "" : " (not found)"}</option>`).join("");
  $("#harness-row").hidden = config.harnesses.length < 2;
  newDlg.showModal();
  newForm.prompt.focus();
}

newForm.prompt.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); newForm.requestSubmit(newForm.querySelector('button[value="ok"]')); }
});

newForm.addEventListener("submit", async (e) => {
  if (e.submitter?.value !== "ok") return;
  e.preventDefault();
  const body = Object.fromEntries(new FormData(newForm));
  try {
    const agent = await api("POST", "/api/agents", body);
    agents.set(agent.id, agent);
    newDlg.close();
    loadConfig();
    if (!body.prompt.trim()) openTerm(agent.id);
    else render();
  } catch (err) {
    $("#new-error").textContent = err.message;
  }
});

// ---- import dialog -------------------------------------------------------------------

const importDlg = $("#import-dlg");
let importable = [];

function renderImportList() {
  const q = $("#import-filter").value.trim().toLowerCase();
  const rows = importable.filter((s) => !q || [s.title, s.cwd, s.last_prompt].join(" ").toLowerCase().includes(q));
  $("#import-list").innerHTML = rows.length ? rows.map((s) => `
    <div class="irow${s.live ? " live" : ""}" data-sid="${esc(s.session_id)}">
      <div class="irow-main">
        <div class="irow-title">${esc(s.title)}${s.live ? `<span class="badge-live">● running in another terminal${s.live_status ? ` (${esc(s.live_status)})` : ""}</span>` : ""}</div>
        <div class="irow-sub"><span class="mono">${esc(s.cwd || "?")}</span> · ${ago(s.updated_at)} ago</div>
        ${s.last_prompt ? `<div class="irow-prompt">You: ${esc(s.last_prompt)}</div>` : ""}
      </div>
      <div class="irow-actions">
        ${s.live
          ? `<button class="small primary" data-mode="takeover" title="Close it in the other terminal and continue here">Take over</button>
             <button class="small" data-mode="fork" title="Leave it running there; continue a copy here">Fork</button>`
          : `<button class="small primary" data-mode="resume">Resume here</button>`}
      </div>
    </div>`).join("") : `<p class="muted">${importable.length ? "No matches." : "No Claude Code sessions found."}</p>`;
}

async function openImportDialog() {
  $("#import-error").textContent = "";
  $("#import-filter").value = "";
  $("#import-list").innerHTML = `<p class="muted">Looking for sessions…</p>`;
  importDlg.showModal();
  $("#import-filter").focus();
  try {
    importable = await api("GET", "/api/import/claude");
    renderImportList();
  } catch (err) {
    $("#import-error").textContent = err.message;
  }
}

$("#import-filter").addEventListener("input", renderImportList);
$("#import-close").onclick = () => importDlg.close();
$("#import-list").addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-mode]");
  if (!btn) return;
  const sid = btn.closest(".irow").dataset.sid;
  const s = importable.find((x) => x.session_id === sid);
  if (btn.dataset.mode === "takeover" &&
      !confirm(`Close "${s.title}" in the other terminal (pid ${s.pid}) and continue it here?`)) return;
  btn.disabled = true;
  btn.textContent = btn.dataset.mode === "takeover" ? "Taking over…" : "Opening…";
  try {
    const agent = await api("POST", "/api/import/claude", { session_id: sid, mode: btn.dataset.mode });
    agents.set(agent.id, agent);
    importDlg.close();
    openTerm(agent.id);
  } catch (err) {
    $("#import-error").textContent = err.message;
    btn.disabled = false;
    renderImportList();
  }
});

// ---- global keys ---------------------------------------------------------------------

document.addEventListener("keydown", (e) => {
  if (current || newDlg.open || importDlg.open || e.ctrlKey || e.metaKey || e.altKey) return;
  if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
  if (e.key === "n") { e.preventDefault(); openNewDialog(); }
  else if (e.key === "i") { e.preventDefault(); openImportDialog(); }
  else if (/^[1-9]$/.test(e.key) && order[+e.key - 1]) { e.preventDefault(); openTerm(order[+e.key - 1]); }
});

$("#new-btn").onclick = openNewDialog;
$("#import-btn").onclick = openImportDialog;

// ---- boot ------------------------------------------------------------------------------

async function loadConfig() {
  try { config = await api("GET", "/api/config"); } catch {}
}

// --debug: send page errors and a diagnostic snapshot to the app's log file.
function debugLog(obj) { fetch("/api/debug-log", { method: "POST", body: JSON.stringify(obj) }).catch(() => {}); }
loadConfig().then(() => {
  if (!config.debug) return;
  window.addEventListener("error", (e) => debugLog({ error: e.message, at: `${e.filename}:${e.lineno}` }));
  window.addEventListener("unhandledrejection", (e) => debugLog({ rejection: String(e.reason) }));
  const cs = (sel, prop) => { const el = document.querySelector(sel); return el && getComputedStyle(el)[prop]; };
  debugLog({
    ua: navigator.userAgent, dpr: devicePixelRatio, viewport: [innerWidth, innerHeight],
    sheets: [...document.styleSheets].map((s) => { try { return `${(s.href || "").split("/").pop()}:${s.cssRules.length}`; } catch (e) { return String(e); } }),
    bodyFont: cs("body", "fontSize"), topbarPadding: cs(".topbar", "padding"), dialogWidth: cs("dialog", "width"),
  });
});

connectEvents();
setInterval(() => { if (!current) render(); }, 10000);
