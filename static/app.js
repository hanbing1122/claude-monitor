/* Claude Code Live Monitor — frontend */

const $ = (s) => document.querySelector(s);

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------
let currentSessionId = null;
let eventSource = null;
let autoScroll = true;
let eventCount = 0;
let scrollRAF = null;

// ---------------------------------------------------------------------------
// Clock
// ---------------------------------------------------------------------------
function tickClock() {
  const el = document.getElementById("clock");
  if (el) el.textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });
}
tickClock();
setInterval(tickClock, 5000);

// ---------------------------------------------------------------------------
// System stats + work status
// ---------------------------------------------------------------------------
async function pollSystem() {
  try {
    const r = await fetch("/api/system");
    const d = await r.json();
    $("#sys-cpu").textContent = d.cpu + "%";
    $("#sys-mem").textContent = d.mem + "%";
    $("#sys-host").textContent = d.hostname;
    if (d.work_status) renderWorkStatus(d.work_status);
  } catch (_) {}
}
pollSystem();
setInterval(pollSystem, 5000);

function renderWorkStatus(ws) {
  const badge = $("#work-badge");
  badge.textContent = ws.label;
  badge.className = "work-badge " + ws.code;
}

// ---------------------------------------------------------------------------
// Sessions
// ---------------------------------------------------------------------------
async function loadSessions() {
  try {
    const r = await fetch("/api/sessions");
    const sessions = await r.json();
    renderSessionSelector(sessions);
    if (sessions.length > 0) {
      renderWorkStatus(sessions[0].work_status || {});
    }
  } catch (_) {}
}

function renderSessionSelector(sessions) {
  const sel = $("#session-select");
  const current = sel.value || currentSessionId;

  sel.innerHTML = sessions.map(s => {
    const label = `${s.cwd.split("/").pop() || s.cwd} · PID ${s.pid}`;
    const selected = s.session_id === current ? "selected" : "";
    return `<option value="${s.session_id}" ${selected}>${esc(label)}</option>`;
  }).join("");

  if (sessions.length === 0) {
    sel.innerHTML = '<option value="">无活跃会话</option>';
    return;
  }

  if (!currentSessionId || !sessions.find(s => s.session_id === currentSessionId)) {
    currentSessionId = sessions[0].session_id;
    sel.value = currentSessionId;
  }

  connectSSE();
}

$("#session-select").addEventListener("change", function () {
  currentSessionId = this.value;
  $("#feed").innerHTML = "";
  eventCount = 0;
  updateEndMsg("连接中...");
  disconnectSSE();
  connectSSE();
});

// ---------------------------------------------------------------------------
// SSE
// ---------------------------------------------------------------------------
function connectSSE() {
  if (!currentSessionId) return;
  disconnectSSE();

  eventSource = new EventSource("/api/stream/" + currentSessionId);

  eventSource.onopen = () => {
    $("#conn-dot").className = "dot green";
    updateEndMsg("已连接，等待活动...");
  };

  eventSource.onmessage = (ev) => {
    try {
      const data = JSON.parse(ev.data);
      handleEvent(data);
    } catch (_) {}
  };

  eventSource.onerror = () => {
    $("#conn-dot").className = "dot red";
    updateEndMsg("连接断开，3秒后重试...");
    eventSource.close();
    setTimeout(connectSSE, 3000);
  };
}

function disconnectSSE() {
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
}

// ---------------------------------------------------------------------------
// Event handling
// ---------------------------------------------------------------------------
function handleEvent(ev) {
  switch (ev.kind) {
    case "user_text":       appendUserText(ev); break;
    case "assistant_text":  appendAssistantText(ev); break;
    case "thinking":        appendCollapsed("col-think", "🤔 思考中", ev.text); break;
    case "tool_call":       appendToolCallCollapsed(ev); break;
    case "tool_result":     appendToolResultCollapsed(ev); break;
    case "turn_meta":       appendMeta(ev); break;
    case "turn_duration":   break; // skip entirely
    case "slash_command":   appendSlashCommand(ev); break;
    case "slash_output":    appendSlashOutput(ev); break;
    case "caught_up":       appendDivider("实时监控中"); break;
    case "heartbeat":       break;
    case "error":           appendEvent("error", "错误", ev.text); break;
    default:                break;
  }
}

// --- User & assistant: always visible ---
function appendUserText(ev) {
  if (!ev.text || ev.text.trim() === "") return;
  const el = document.createElement("div");
  el.className = "event user";
  el.innerHTML = `<div class="ev-label"><span>你</span></div><div class="ev-body">${esc(ev.text)}</div>`;
  appendToFeed(el);
}

function appendAssistantText(ev) {
  if (!ev.text || ev.text.trim() === "") return;
  const text = ev.text.length > 8000 ? ev.text.slice(0, 8000) + "\n\n... [已截断]" : ev.text;

  const el = document.createElement("div");
  el.className = "event assistant";
  const content = renderMarkdown(text);
  el.innerHTML = `<div class="ev-label"><span>Claude</span></div><div class="ev-body md-body">${content}</div>`;
  appendToFeed(el);
}

// --- Collapsed: thinking, tool_call, tool_result ---
function appendCollapsed(cssClass, icon, summary) {
  const short = summary.slice(0, 80).replace(/\n/g, " ");
  const el = document.createElement("div");
  el.className = `event collapsed ${cssClass}`;
  el._icon = icon;
  el._expanded = false;
  el._expandedHTML = `<div class="ev-body">${esc(summary)}</div>`;
  el._expandedClass = "think-expanded";
  el._summary = summary;
  el.innerHTML = `
    <span class="col-icon">${icon}</span>
    <span class="col-summary">${esc(short)}</span>
    <span class="col-chevron">›</span>
  `;
  el.addEventListener("click", () => toggleCollapsed(el, cssClass, summary));
  appendToFeed(el);
}

function appendToolCallCollapsed(ev) {
  const summary = `${ev.tool_name} — ${ev.input_summary || ""}`;
  const el = document.createElement("div");
  el.className = "event collapsed col-tool";
  el._icon = "🔧";
  el._expanded = false;
  el._summary = summary;

  // Build detailed expanded view from full input object
  let detailHTML = `<div class="ev-label" style="margin-bottom:8px">
    <span>工具调用</span>
    <span class="tool-badge">${esc(ev.tool_name)}</span>
  </div>`;
  if (ev.input && Object.keys(ev.input).length > 0) {
    for (const [key, val] of Object.entries(ev.input)) {
      const strVal = typeof val === "string" ? val : JSON.stringify(val, null, 2);
      const displayVal = strVal.length > 800 ? strVal.slice(0, 800) + "\n... [过长已截断]" : strVal;
      detailHTML += `<div style="margin-bottom:8px">
        <div style="font-size:10px;color:var(--text-dim);margin-bottom:2px;text-transform:uppercase">${esc(key)}</div>
        <pre style="font-size:12px;white-space:pre-wrap;word-break:break-all;background:rgba(0,0,0,0.2);padding:6px 8px;border-radius:4px;margin:0;font-family:inherit">${esc(displayVal)}</pre>
      </div>`;
    }
  } else {
    detailHTML += `<div class="ev-body">${esc(ev.input_summary || "无详情")}</div>`;
  }

  el._expandedHTML = detailHTML;
  el._expandedClass = "tool-expanded";
  el.innerHTML = `
    <span class="col-icon">🔧</span>
    <span class="col-summary">${esc(summary.slice(0, 100))}</span>
    <span class="col-chevron">›</span>
  `;
  el.addEventListener("click", () => toggleCollapsed(el, "col-tool", summary));
  appendToFeed(el);
}

function appendToolResultCollapsed(ev) {
  const content = ev.content || "";
  const len = content.length;
  const icon = ev.is_error ? "⚠️" : "↳";
  const summary = `${icon} 输出 (${len} 字符)`;

  const el = document.createElement("div");
  el.className = "event collapsed";
  el._icon = icon;
  el._expanded = false;
  el._summary = summary;
  const preview = len > 1000 ? content.slice(0, 1000) + "\n... [已截断]" : content;
  el._expandedHTML = `<pre>${esc(preview)}</pre>`;
  el._expandedClass = "result-expanded";
  el.innerHTML = `
    <span class="col-icon">${icon}</span>
    <span class="col-summary">${summary}</span>
    <span class="col-chevron">›</span>
  `;
  el.addEventListener("click", () => toggleCollapsed(el, "", summary));
  appendToFeed(el);
}

function toggleCollapsed(el, cssClass, fullSummary) {
  el._expanded = !el._expanded;
  const icon = el._icon || "";
  const short = (fullSummary || "").slice(0, 80).replace(/\n/g, " ");

  if (el._expanded) {
    el.className = `event expanded ${el._expandedClass || ""}`;
    el.innerHTML = `
      <div class="exp-header" onclick="event.stopPropagation();this.parentElement._expanded=false;toggleCollapsed(this.parentElement,'${cssClass}','${escAttr(fullSummary)}')">
        <span>${icon}</span>
        <span style="flex:1">${esc(short)}</span>
        <span style="font-size:12px;font-weight:600">‹ 收起</span>
      </div>
      ${el._expandedHTML || ""}
    `;
  } else {
    el.className = `event collapsed ${cssClass}`;
    el.innerHTML = `
      <span class="col-icon">${icon}</span>
      <span class="col-summary">${esc(short)}</span>
      <span class="col-chevron">›</span>
    `;
    // Re-attach click listener (wiped by innerHTML replacement)
    el.addEventListener("click", () => toggleCollapsed(el, cssClass, fullSummary));
  }
}

// --- Meta: ultra compact, tap to reveal ---
function appendMeta(ev) {
  const tokens = `${ev.input_tokens}+${ev.output_tokens}`;
  const el = document.createElement("div");
  el.className = "event meta";
  el.innerHTML = `${ev.model || ""} · ${tokens} tokens`;
  el.title = `stop_reason: ${ev.stop_reason || "?"}`;
  appendToFeed(el);
}

function appendDivider(text) {
  const el = document.createElement("div");
  el.className = "event divider";
  el.textContent = text;
  appendToFeed(el);
}

// Slash command (e.g., /context, /help)
function appendSlashCommand(ev) {
  const cmd = (ev.command || "?").replace(/^\//, "");  // strip leading / if present
  const el = document.createElement("div");
  el.className = "event collapsed";
  el._icon = "⌨";
  el._expanded = false;
  el._summary = `/${cmd}`;
  el._expandedHTML = `<div style="font-size:12px;color:var(--text-dim)">本地命令: <code>/${esc(cmd)}</code></div>`;
  el._expandedClass = "";
  el.innerHTML = `
    <span class="col-icon">⌨</span>
    <span class="col-summary">/${esc(cmd)}</span>
    <span class="col-chevron">›</span>
  `;
  el.addEventListener("click", () => toggleCollapsed(el, "", `/${cmd}`));
  appendToFeed(el);
}

// Slash command output
function appendSlashOutput(ev) {
  const content = ev.content || "";
  if (!content.trim()) return;
  const el = document.createElement("div");
  el.className = "event collapsed";
  el._icon = "↳";
  el._expanded = false;
  const short = content.slice(0, 80).replace(/\n/g, " ");
  el._summary = short;
  const preview = content.length > 1000 ? content.slice(0, 1000) + "\n... [已截断]" : content;
  el._expandedHTML = `<pre>${esc(preview)}</pre>`;
  el._expandedClass = "result-expanded";
  el.innerHTML = `
    <span class="col-icon">↳</span>
    <span class="col-summary">${esc(short)}</span>
    <span class="col-chevron">›</span>
  `;
  el.addEventListener("click", () => toggleCollapsed(el, "", short));
  appendToFeed(el);
}

// ---------------------------------------------------------------------------
// Feed management with auto-scroll
// ---------------------------------------------------------------------------
function appendToFeed(el) {
  const feed = $("#feed");
  feed.appendChild(el);
  eventCount++;

  // Cap events to avoid DOM bloat
  while (feed.children.length > 300) {
    feed.firstElementChild.remove();
  }

  // Always scroll to latest after a new event
  scrollToLatest();
}

function scrollToLatest() {
  // Cancel any pending scroll
  if (scrollRAF) cancelAnimationFrame(scrollRAF);

  scrollRAF = requestAnimationFrame(() => {
    scrollRAF = null;
    // Only auto-scroll if user hasn't manually scrolled up far
    if (autoScroll) {
      const inputArea = $("#input-area");
      const offset = inputArea ? inputArea.offsetHeight + 20 : 140;
      window.scrollTo({
        top: document.body.scrollHeight - window.innerHeight + offset,
        behavior: "smooth",
      });
    }
  });
}

function updateEndMsg(msg) {
  $("#end-msg").textContent = msg;
}

// Smart auto-scroll: pause when user scrolls up, resume when near bottom
let scrollTimeout = null;
window.addEventListener("scroll", () => {
  if (scrollTimeout) clearTimeout(scrollTimeout);

  scrollTimeout = setTimeout(() => {
    const inputArea = $("#input-area");
    const bottomOffset = inputArea ? inputArea.offsetHeight + 60 : 120;
    const nearBottom = window.innerHeight + window.scrollY >= document.body.scrollHeight - bottomOffset;

    if (nearBottom) {
      autoScroll = true;
    } else {
      autoScroll = false;
    }
  }, 300);
}, { passive: true });

// Also resume auto-scroll when user taps near bottom
window.addEventListener("click", (e) => {
  const nearBottom = window.innerHeight + window.scrollY >= document.body.scrollHeight - 200;
  if (nearBottom) {
    autoScroll = true;
    scrollToLatest();
  }
}, { passive: true });

// ---------------------------------------------------------------------------
// Command input + queue
// ---------------------------------------------------------------------------
const inputEl = $("#prompt-input");
const sendBtn = $("#send-btn");

// IME composition handling — don't submit while composing Chinese/Japanese
let isComposing = false;
inputEl.addEventListener("compositionstart", () => { isComposing = true; });
inputEl.addEventListener("compositionend", () => { isComposing = false; });

inputEl.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !isComposing) {
    e.preventDefault();
    sendPrompt();
  }
});

sendBtn.addEventListener("click", sendPrompt);

async function sendPrompt() {
  const text = inputEl.value.trim();
  if (!text) return;

  inputEl.value = "";
  sendBtn.disabled = true;

  try {
    const r = await fetch("/api/queue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
    const item = await r.json();
    if (item.id) {
      loadQueue();
    }
  } catch (_) {}

  sendBtn.disabled = false;
  inputEl.focus();
}

// ---------------------------------------------------------------------------
// History loading
// ---------------------------------------------------------------------------
async function loadFullHistory() {
  if (!currentSessionId) return;
  updateEndMsg("加载历史记录...");

  try {
    const r = await fetch(`/api/history/${currentSessionId}?limit=500`);
    const data = await r.json();
    if (!data.events) return;

    // Clear feed and render all events
    const feed = $("#feed");
    feed.innerHTML = "";
    eventCount = 0;

    for (const ev of data.events) {
      handleEvent(ev);
    }
    const moreMsg = data.has_more ? " (还有更多)" : "";
    updateEndMsg(`已加载 ${data.events.length} 条${moreMsg} · 实时监控中`);
    autoScroll = true;
    scrollToLatest();
  } catch (_) {
    updateEndMsg("加载历史失败");
  }
}

async function loadQueue() {
  try {
    const r = await fetch("/api/queue");
    const data = await r.json();
    renderQueue(data.items || []);
    if (data.work_status) renderWorkStatus(data.work_status);
  } catch (_) {}
}

function renderQueue(items) {
  const list = $("#queue-list");
  if (items.length === 0) {
    list.innerHTML = "";
    return;
  }

  list.innerHTML = items.map(item => {
    const label = item.status === "sending" ? "发送中" :
                  item.status === "done" ? "已发送" :
                  item.status === "failed" ? "失败" : "排队中";
    const canRemove = item.status === "queued";
    return `<div class="queue-item">
      <span class="qi-status ${item.status}"></span>
      <span class="qi-text">${esc(item.text)}</span>
      <span style="font-size:10px;color:var(--text-dim)">${label}</span>
      ${canRemove ? `<span class="qi-remove" data-id="${item.id}" onclick="removeQueue('${item.id}')">✕</span>` : ""}
    </div>`;
  }).join("");
}

async function removeQueue(id) {
  try {
    await fetch("/api/queue?id=" + id, { method: "DELETE" });
    loadQueue();
  } catch (_) {}
}

// Load queue periodically
loadQueue();
setInterval(loadQueue, 3000);

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
function esc(s) {
  const div = document.createElement("div");
  div.textContent = s;
  return div.innerHTML;
}
function escAttr(s) {
  return (s || "").replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/\\/g, "\\\\");
}

function toggleBodyExpand(el) {
  const body = el.parentElement.querySelector(".ev-body");
  if (body.classList.contains("clamped")) {
    body.classList.remove("clamped");
    el.textContent = "收起 ▲";
  } else {
    body.classList.add("clamped");
    el.textContent = "展开 ▼";
  }
}

// ---------------------------------------------------------------------------
// Lightweight Markdown renderer
// ---------------------------------------------------------------------------
function renderMarkdown(text) {
  let html = esc(text);
  // Code blocks (must come before inline code)
  html = html.replace(/```(\w*)\n([\s\S]*?)```/g, (_, lang, code) =>
    `<pre><code>${code.trim()}</code></pre>`
  );
  // Inline code
  html = html.replace(/`([^`]+)`/g, '<code>$1</code>');
  // Bold
  html = html.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  // Italic
  html = html.replace(/\*([^*]+)\*/g, '<em>$1</em>');
  // Headers (h1-h3)
  html = html.replace(/^### (.+)$/gm, '<h3>$1</h3>');
  html = html.replace(/^## (.+)$/gm, '<h2>$1</h2>');
  html = html.replace(/^# (.+)$/gm, '<h1>$1</h1>');
  // Unordered lists — group consecutive <li> into <ul>
  html = html.replace(/^- (.+)$/gm, '<li>$1</li>');
  html = html.replace(/((?:<li>.*?<\/li>\s*)+)/g, '<ul>$1</ul>');
  // Blockquote
  html = html.replace(/^&gt; (.+)$/gm, '<blockquote>$1</blockquote>');
  // Horizontal rules
  html = html.replace(/^---$/gm, '<hr>');
  // Links
  html = html.replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<a href="$2" target="_blank">$1</a>');
  // Double newlines → paragraph break
  html = html.replace(/\n\n/g, '<br><br>');
  return html;
}

// ---------------------------------------------------------------------------
// Settings modal (password change)
// ---------------------------------------------------------------------------
function openSettings() {
  document.getElementById("settings-modal").style.display = "flex";
  document.getElementById("set-current-pw").value = "";
  document.getElementById("set-new-pw").value = "";
  document.getElementById("set-confirm-pw").value = "";
  document.getElementById("pw-msg").textContent = "";
  document.getElementById("pw-msg").className = "msg";
}

function closeSettings() {
  document.getElementById("settings-modal").style.display = "none";
}

async function savePassword() {
  const current = document.getElementById("set-current-pw").value;
  const newPw = document.getElementById("set-new-pw").value;
  const confirm = document.getElementById("set-confirm-pw").value;
  const msg = document.getElementById("pw-msg");
  const btn = document.getElementById("save-pw-btn");

  if (!newPw || newPw.length < 4) {
    msg.textContent = "新密码至少4位"; msg.className = "msg error"; return;
  }
  if (newPw !== confirm) {
    msg.textContent = "两次密码不一致"; msg.className = "msg error"; return;
  }

  btn.disabled = true; btn.textContent = "保存中...";
  try {
    const r = await fetch("/api/password", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({current_password: current, new_password: newPw})
    });
    const d = await r.json();
    if (d.ok) {
      msg.textContent = "✓ " + d.message; msg.className = "msg ok";
      setTimeout(closeSettings, 1500);
    } else {
      msg.textContent = d.error; msg.className = "msg error";
    }
  } catch(e) {
    msg.textContent = "网络错误"; msg.className = "msg error";
  }
  btn.disabled = false; btn.textContent = "保存";
}

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------
loadSessions();
setInterval(loadSessions, 10000);
