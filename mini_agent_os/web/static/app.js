"use strict";
const $ = id => document.getElementById(id);
const paths = {
  database: "M4 5a8 3 0 1 0 16 0 8 3 0 1 0-16 0 M4 5v14a8 3 0 0 0 16 0V5 M4 12a8 3 0 0 0 16 0",
  plus: "M5 12h14M12 5v14", close:"M6 6l12 12M6 18 18 6",
  activity:"M2 12h5l3-9 4 18 3-9h5", check:"M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M7.5 12l3 3 6-6",
  human:"M14 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0M2 21v-2a6 6 0 0 1 6-6h4a6 6 0 0 1 4 1.5M20 8v6m0 4v.1",
  layers:"M2 7l10-5 10 5-10 5z M2 12l10 5 10-5M2 17l10 5 10-5",
  process:"M3 4h18v16H3z M3 10h18M3 15h18M9 10v10",
  inspect:"M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0",
  pointer:"M7 7l14 6-6 2-2 6zM5 2V1M2 5H1M3 3 2 2M2 10l2-1M10 2 9 4",
  history:"M3 12a9 9 0 1 0 2-6L3 8m0-5v5h5M12 7v5l3 2",
  terminal:"M4 5l7 7-7 7M13 19h8", chevron:"M6 15l6-6 6 6",
  stop:"M5 5h14v14H5z", play:"M6 4l13 8-13 8z", pause:"M8 5v14M16 5v14"
};
function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function icon(name) {
  const holder = el("i");
  // Only the hard-coded icon paths above are rendered as markup.
  holder.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" fill="none"><path d="' + paths[name] + '"/></svg>';
  return holder;
}
document.querySelectorAll("[data-icon]").forEach(node => node.replaceWith(icon(node.dataset.icon)));
const num = value => value.toLocaleString("en-US");
const terminal = p => ["KILLED", "TERMINATED"].includes(p.status);
const stamp = value => new Date(value).toLocaleTimeString("en-GB", {hour12:false});
const statusBadge = status => el("span", status, "status " + status);
let selected = null, activeOnly = false, processes = [], mode = "", reviewVersion = "";
let busy = false, queued = false, timer, killTarget, selectionVersion = 0, sharedBudget = true;
function notice(message = "") {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}
async function api(path, data, version) {
  const headers = {};
  if (version) headers["If-Match"] = '"' + version + '"';
  if (data) headers["Content-Type"] = "application/json";
  const res = await fetch("/api/" + path, {
    method:data ? "POST" : "GET", cache:"no-store", headers,
    body:data ? JSON.stringify(data) : undefined
  });
  const json = await res.json();
  if (!res.ok) {
    const msg = Array.isArray(json.detail) ? json.detail.map(e => e.msg).join(", ") : json.detail;
    throw new Error(msg || "Request failed (" + res.status + ")");
  }
  return json;
}
function overview(s) {
  mode = s.mode;
  $("mode").textContent = mode.toUpperCase();
  const preflight = s.connectivity;
  const modelStatus = $("model-connectivity");
  modelStatus.hidden = !preflight;
  modelStatus.classList.toggle("failed", Boolean(preflight && !preflight.ok));
  if (preflight) {
    const state = preflight.ok ? "Model reachable" : preflight.category;
    modelStatus.textContent = state + " · " + Math.round(preflight.latency_ms) + " ms · " +
      preflight.endpoint + " via " + (preflight.proxy_used || "direct") +
      (preflight.ok ? "" : " · " + preflight.sanitized_message);
  }
  $("database").textContent = s.db_path.split(/[\\/]/).pop();
  $("database").title = s.db_path + "\n" + s.workspace_root;
  const c = s.counts;
  sharedBudget = s.shared_tree_budget;
  $("active").textContent = num(Object.values(c).reduce((a,b) => a+b, 0) - c.KILLED - c.TERMINATED);
  $("running").textContent = c.RUNNING + "/" + (s.max_concurrent_llm || 1) + " running";
  $("waiting").textContent = num(c.WAITING_HUMAN);
  $("attention").classList.toggle("alert", c.WAITING_HUMAN > 0);
  $("waiting-label").textContent = c.WAITING_HUMAN ? "needs input" : "pending";
  $("completed").textContent = num(c.TERMINATED);
  $("killed").textContent = num(c.KILLED);
  $("killed").classList.toggle("nonzero", c.KILLED > 0);
  $("tokens").textContent = num(s.total_tokens);
  if (!s.running) notice("The kernel stopped. Restart the console to resume scheduling.");
}
function pidButton(pid, cls = "link") {
  const button = el("button", String(pid), cls);
  button.title = "Inspect PID " + pid;
  button.onclick = event => {event.stopPropagation(); select(pid);};
  return button;
}
function select(pid) {
  selectionVersion++;
  if (pid !== selected) {
    reviewVersion = "";
    $("inspection").hidden = true;
    $("inspection").scrollTop = 0;
  }
  selected = pid;
  if (activeOnly && processes.some(p => p.pid === pid && terminal(p))) activeOnly = false;
  table();
  refresh();
  if (window.matchMedia("(max-width: 1020px)").matches) {
    document.querySelector(".inspector").scrollIntoView({block:"start"});
  }
}
function confirmKill(p, tree) {
  killTarget = "processes/" + p.pid + (tree ? "/kill-tree" : "/kill");
  $("kill-heading").textContent = tree ? "Kill subtree at PID " + p.pid + "?" : "Kill PID " + p.pid + "?";
  $("kill-goal").textContent = tree ? "This stops PID " + p.pid + " and all active descendants. " + p.goal : p.goal;
  $("kill-form").querySelector(".danger").textContent = tree ? "Kill tree" : "Kill process";
  $("kill-form").querySelector(".error").textContent = "";
  $("kill-dialog").showModal();
}
function pauseButton(p, compact = false) {
  const resume = p.status === "PAUSED";
  const label = p.pause_requested ? "Pausing" : resume ? "Resume" : "Pause";
  const button = el("button", compact ? "" : label, "pause");
  button.title = label + " PID " + p.pid;
  button.setAttribute("aria-label", button.title);
  button.prepend(icon(resume ? "play" : "pause"));
  button.disabled = p.pause_requested;
  button.onclick = async event => {
    event.stopPropagation();
    button.disabled = true;
    try {
      await api("processes/" + p.pid + (resume ? "/resume" : "/pause"), {});
      await refresh();
    } catch (error) {
      notice(error.message);
      button.disabled = false;
    }
  };
  return button;
}
function table() {
  const list = activeOnly ? processes.filter(p => !terminal(p)) : processes;
  $("count").textContent = list.length;
  $("total").textContent = "Showing " + list.length + " of " + processes.length + " processes";
  $("all-filter").setAttribute("aria-pressed", String(!activeOnly));
  $("active-filter").setAttribute("aria-pressed", String(activeOnly));
  $("empty").hidden = list.length !== 0;
  const filtered = activeOnly && processes.length > 0;
  $("empty-title").textContent = filtered ? "No active processes" : "No processes yet";
  $("empty-message").textContent = filtered ? "All processes have finished." : "Submit a task to start monitoring it here.";
  const action = $("empty-action");
  const demo = mode !== "live" && !filtered;
  action.replaceChildren(icon(demo ? "play" : "plus"), filtered ? "Show all processes" : demo ? "Run demo task" : "Submit Task");
  action.onclick = filtered ? () => setFilter(false) : demo ? runDemo : openSubmit;
  const rows = document.createDocumentFragment();
  for (const p of list) {
    const row = el("tr");
    row.dataset.pid = p.pid;
    row.classList.toggle("selected", selected === p.pid);
    row.onclick = () => select(p.pid);
    const pid = el("td"), parent = el("td"), status = el("td"), budget = el("td"), actions = el("td");
    pid.append(pidButton(p.pid));
    parent.append(p.parent_pid ? pidButton(p.parent_pid) : "–");
    const goal = el("td", p.goal, "goal");
    goal.title = p.goal;
    status.append(statusBadge(p.status));
    const ratio = p.token_budget ? p.token_used / p.token_budget : 1;
    const progress = el("progress", undefined, ratio >= 1 ? "over" : ratio > 0.8 ? "warn" : "");
    progress.setAttribute("aria-label", "PID " + p.pid + " token budget");
    progress.value = Math.min(1, ratio);
    budget.append(num(p.token_used) + " / " + num(p.token_budget), progress);
    if (!terminal(p)) {
      if (p.root_pid != null && p.status !== "WAITING_HUMAN") actions.append(pauseButton(p, true));
      const kill = el("button", "Kill", "kill");
      kill.prepend(icon("stop"));
      kill.setAttribute("aria-label", "Kill PID " + p.pid);
      kill.onclick = event => {
        event.stopPropagation();
        confirmKill(p, false);
      };
      actions.append(kill);
    }
    row.append(pid, parent, goal, status, el("td", p.priority), el("td", p.step_count + "/" + p.max_steps), budget, actions);
    rows.append(row);
  }
  $("rows").replaceChildren(rows);
}
function setFilter(value) {activeOnly = value; table();}
$("active-filter").onclick = () => setFilter(true);
$("all-filter").onclick = () => setFilter(false);

function eventColor(kind) {
  if (["KILLED", "ERROR", "REJECTED"].includes(kind)) return "#fb7185";
  if (kind.endsWith("REQUIRED")) return "#ffbf58";
  if (["EXIT", "APPROVED", "SUBMIT"].includes(kind)) return "#39cb9b";
  if (kind.startsWith("MEMORY") || kind.startsWith("IPC")) return "#b399ff";
  return "#75a5fa";
}
function sourceBlock(text) {
  const block = el("pre");
  const tokens = /#[^\n]*|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|\b(?:as|def|for|from|if|import|in|print|return|with|while|True|False|None|true|false|null)\b/g;
  let start = 0;
  for (const match of text.matchAll(tokens)) {
    const token = match[0];
    const kind = token[0] === "#" ? "comment" : /["']/.test(token[0]) ? "literal" : "keyword";
    block.append(text.slice(start, match.index), el("span", token, kind));
    start = match.index + token.length;
  }
  block.append(text.slice(start));
  return block;
}
function review(p) {
  const panel = $("review");
  const key = p.pid + "/" + p.updated_at;
  if (reviewVersion === key) return;
  reviewVersion = key;
  panel.hidden = p.status !== "WAITING_HUMAN" || !p.pending_syscall;
  panel.replaceChildren();
  if (panel.hidden) return;
  const {syscall, args} = p.pending_syscall;
  const question = syscall === "sys_ask_human";
  const title = el("h3", question ? "Reply needed" : "Approval required");
  title.prepend(icon("human"));
  panel.append(title);
  if (question) panel.append(el("p", args.question || "Please provide a reply."));
  else {
    panel.append(el("p", syscall));
    if (syscall === "sys_exec_py") {
      panel.append(sourceBlock(args.code), el("small", "Timeout " + (args.timeout_sec ?? 10) + " s"));
    } else panel.append(sourceBlock(JSON.stringify(args, null, 2)));
  }
  const form = el("form"), input = el("input");
  input.placeholder = question ? "Your reply" : "Reason for rejection (optional)";
  input.setAttribute("aria-label", input.placeholder);
  input.required = question;
  const approve = el("button", question ? "Send Reply" : "Approve & Run", "primary");
  approve.type = question ? "submit" : "button";
  form.append(input, approve);
  if (!question) {
    const reject = el("button", "Reject", "reject");
    reject.type = "button";
    reject.onclick = () => decide("reject", {reason:input.value});
    approve.onclick = () => decide("approve", {});
    form.append(reject);
  }
  form.onsubmit = e => {
    e.preventDefault();
    if (question && input.value.trim()) decide("reply", {text:input.value});
  };
  const error = el("div", "", "error");
  error.setAttribute("role", "alert");
  panel.append(form, error);
  async function decide(action, data) {
    await perform(form, error, async () => {
      await api("processes/" + p.pid + "/" + action, data, p.updated_at);
      await refresh();
    });
  }
}
function hasActiveSubtree(p) {
  if (!terminal(p)) return true;
  const parents = new Map(processes.map(row => [row.pid, row.parent_pid]));
  return processes.some(row => {
    if (terminal(row) || row.root_pid !== p.root_pid) return false;
    for (let id = row.parent_pid; id; id = parents.get(id)) {
      if (id === p.pid) return true;
    }
    return false;
  });
}
function inspect(p) {
  $("pid").textContent = p ? "PID " + p.pid : "";
  $("no-selection").hidden = !!p;
  $("inspection").hidden = !p;
  if (!p) return;
  review(p);
  const meta = $("metadata");
  meta.replaceChildren(statusBadge(p.status));
  if (p.parent_pid) meta.append("  Parent ", pidButton(p.parent_pid));
  const controls = el("div", undefined, "controls");
  if (p.root_pid != null && !terminal(p) && p.status !== "WAITING_HUMAN") controls.append(pauseButton(p));
  if (p.root_pid != null && p.children.length && hasActiveSubtree(p)) {
    const tree = el("button", "Kill tree", "kill");
    tree.onclick = () => confirmKill(p, true);
    controls.append(tree);
  }
  if (controls.childElementCount) meta.append(controls);
  if (p.wait_until != null) {
    const target = p.wait_target_pid ? " · PID " + p.wait_target_pid : "";
    meta.append(el("div", "Deadline" + target, "label"), el("p", new Date(p.wait_until * 1000).toLocaleString()));
  }
  if (sharedBudget && p.tree_token_budget != null) {
    meta.append(el("div", "Tree budget · root PID " + p.root_pid, "label"),
                el("p", num(p.tree_token_used) + " / " + num(p.tree_token_budget) + " tokens"));
  }
  for (const [title, value] of [["Goal", p.goal], ["Result", p.result], ["Error", p.error_reason]]) {
    if (value !== null) meta.append(el("div", title, "label"), el("p", value));
  }
  const stats = el("div", undefined, "substats");
  for (const [title, n] of [["memory_pages", p.memory_pages_count], ["unread_ipc", p.unread_ipc_count]]) {
    const stat = el("div");
    stat.append(el("strong", num(n)), title);
    stats.append(stat);
  }
  meta.append(stats);
  if (p.received_grants) {
    meta.append(el("div", "Received file grants", "label"), el("p", num(p.received_grants)));
  }
  const denied = Object.entries(p.permissions || {}).filter(([, allowed]) => !allowed).map(([key]) => key);
  if (denied.length) meta.append(el("div", "Denied permissions", "label"), el("p", denied.join(", ")));
  if (p.children.length) {
    meta.append(el("div", "Children", "label"));
    for (const child of p.children) {
      const button = pidButton(child.pid, "child " + child.status);
      button.prepend("PID ");
      button.title = child.goal + " · " + child.status;
      meta.append(button);
    }
  }
  $("history").replaceChildren(...p.events.map(event => {
    const item = el("li");
    item.style.setProperty("--event", eventColor(event.event_type));
    item.append(el("time", stamp(event.created_at)), el("b", event.event_type), el("div", event.summary));
    return item;
  }));
}
async function refresh() {
  if (busy) {queued = true; return;}
  busy = true;
  try {
    const version = selectionVersion;
    const [system, rows] = await Promise.all([api("system"), api("processes")]);
    if (version !== selectionVersion) return;
    notice();
    overview(system);
    processes = rows;
    if (!rows.some(p => p.pid === selected)) {
      selected = (rows.find(p => p.status === "WAITING_HUMAN") || rows.at(-1))?.pid ?? null;
    }
    table();
    const pid = selected;
    const p = pid ? await api("processes/" + pid) : null;
    if (version === selectionVersion) inspect(p);
  } catch (e) {
    notice("Refresh failed. " + e.message);
  } finally {
    busy = false;
    if (queued) {queued = false; schedule();}
  }
}
function schedule() {
  if (timer) return;
  timer = setTimeout(() => {timer = null; refresh();}, 100);
}
async function perform(form, error, fn) {
  const buttons = form.querySelectorAll("button");
  buttons.forEach(b => b.disabled = true);
  error.textContent = "";
  try {await fn();}
  catch (e) {error.textContent = e.message; schedule();}
  finally {buttons.forEach(b => b.disabled = false);}
}
function openSubmit() {
  $("mode-note").textContent = {
    "mock":"Offline demo · Review a Python call, then answer a question.",
    "mock-team":"Offline demo · Two child processes send results to their parent.",
    "live":"Live model · Uses the configured model and token budget."
  }[mode] || "";
  $("task-form").querySelector(".error").textContent = "";
  $("submit-dialog").showModal();
}
async function submit(data) {
  const task = await api("processes", data);
  activeOnly = false;
  select(task.pid);
}
async function runDemo() {
  $("empty-action").disabled = true;
  try {await submit({goal:mode === "mock-team" ? "Collect north and south reports" : "Review a Python task"});}
  catch (e) {notice(e.message);}
  finally {$("empty-action").disabled = false;}
}
$("submit-task").onclick = openSubmit;
$("task-form").onsubmit = e => {
  e.preventDefault();
  const form = e.currentTarget, data = Object.fromEntries(new FormData(form));
  for (const key of ["priority", "token_budget", "max_steps"]) data[key] = Number(data[key]);
  data.permissions = {};
  for (const input of form.querySelectorAll('input[name^="allow-"]')) {
    data.permissions[input.name.slice(6)] = input.checked;
    delete data[input.name];
  }
  perform(form, form.querySelector(".error"), async () => {
    await submit(data);
    $("submit-dialog").close();
    form.reset();
  });
};
$("kill-form").onsubmit = e => {
  e.preventDefault();
  const form = e.currentTarget;
  perform(form, form.querySelector(".error"), async () => {
    await api(killTarget, {});
    $("kill-dialog").close();
    await refresh();
  });
};
document.querySelectorAll("[data-close]").forEach(b => b.onclick = () => b.closest("dialog").close());
$("toggle-stream").onclick = () => {
  $("feed").hidden = !$("feed").hidden;
  $("toggle-stream").setAttribute("aria-expanded", String(!$("feed").hidden));
  if (!$("feed").hidden) $("feed").scrollTop = $("feed").scrollHeight;
};
function connected(ok) {
  document.body.classList.toggle("connected", ok);
  $("connection").textContent = ok ? "SSE connected" : "Reconnecting";
  document.querySelector(".live-label").textContent = ok ? "LIVE" : "OFFLINE";
}
const source = new EventSource("/api/events/stream");
source.onopen = () => {connected(true); refresh();};
source.onerror = () => connected(false);
source.onmessage = ({data}) => {
  const event = JSON.parse(data);
  const feed = $("feed"), line = el("div");
  line.style.setProperty("--event", eventColor(event.event_type));
  const pid = pidButton(event.pid);
  pid.prepend("PID ");
  line.append(el("time", stamp(event.created_at)), pid, el("b", event.event_type), el("span", event.summary));
  feed.querySelector(".idle-line")?.remove();
  feed.append(line);
  while (feed.childElementCount > 30) feed.firstElementChild.remove();
  feed.scrollTop = feed.scrollHeight;
  $("stream-count").textContent = feed.childElementCount + " / 30";
  schedule();
};
refresh();
