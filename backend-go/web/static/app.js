// Nexus AI browser client. Talks only to this origin: POST /ask and GET /healthz.
// Everything from the server is inserted as text (never innerHTML).
"use strict";

const STATES = ["AL","AK","AZ","AR","CA","CO","CT","DE","DC","FL","GA","HI","ID","IL","IN","IA","KS","KY","LA","ME",
  "MD","MA","MI","MN","MS","MO","MT","NE","NV","NH","NJ","NM","NY","NC","ND","OH","OK","OR","PA","RI","SC","SD",
  "TN","TX","UT","VT","VA","WA","WV","WI","WY"];
const REQUEST_TIMEOUT_MS = 100000;

const $ = (id) => document.getElementById(id);
let sessionId = "";
let turn = 0;
let busy = false;

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === undefined || c === null || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

function newSessionId() {
  if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
  return "s-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
}

function todayISO() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function fmtMs(ms) {
  if (typeof ms !== "number" || !isFinite(ms)) return "";
  if (ms < 1) return "<1 ms";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(1)} s`;
}

function scrollToBottom() {
  const t = $("thread");
  t.scrollTop = t.scrollHeight;
}

function startSession() {
  sessionId = newSessionId();
  $("session-id").textContent = sessionId.slice(0, 8);
  $("session-id").title = sessionId;
  const thread = $("thread");
  thread.replaceChildren($("empty") || buildEmpty());
  $("empty").hidden = false;
  $("question").focus();
}

function buildEmpty() {
  return el("div", { id: "empty", class: "empty" },
    el("h1", null, "Ask about Medicare prior authorization"),
    el("p", null, "Enter a CPT/HCPCS code, a service, or a coverage-policy question."));
}

// ---------- rendering an answer ----------

// Turns "[1]" into a button that highlights source 1, and **x** into bold. Other text stays plain.
function renderAnswerText(text, citeIds) {
  const out = el("div", { class: "text" });
  const parts = String(text || "").split(/(\[\d+\]|\*\*[^*\n]+\*\*)/g);
  for (const part of parts) {
    if (!part) continue;
    const cite = part.match(/^\[(\d+)\]$/);
    if (cite && citeIds[cite[1]]) {
      const target = citeIds[cite[1]];
      out.append(el("button", { type: "button", class: "cite", "aria-label": `Show source ${cite[1]}`,
        onclick: () => flashSource(target) }, part));
    } else if (/^\*\*[^*]+\*\*$/.test(part)) {
      out.append(el("strong", null, part.slice(2, -2)));
    } else {
      out.append(part);
    }
  }
  return out;
}

function flashSource(id) {
  const node = document.getElementById(id);
  if (!node) return;
  node.scrollIntoView({ behavior: "smooth", block: "nearest" });
  node.classList.add("flash");
  setTimeout(() => node.classList.remove("flash"), 1400);
}

function appliesLabel(state) {
  return state ? `Applies in ${state}` : "States";
}

function appliesText(v, state) {
  if (v === "yes") return el("span", { class: "yes" }, state ? "Yes" : "All states");
  if (v === "no") return el("span", { class: "no" }, "No");
  return state ? "Not specified" : "Depends on state";
}

function paBadge(f, state) {
  if (f.requires_prior_auth) return el("span", { class: "badge badge-req" }, "Prior auth required");
  let why = "No prior auth required";
  if (f.applies_in_state === "no") why = `Not required in ${state || "this state"}`;
  else if (!f.in_effect) why = "Not in effect on this date";
  return el("span", { class: "badge badge-none" }, why);
}

// One primary entry per code+program wins over its associated duplicate.
function dedupeFindings(findings) {
  const seen = new Map();
  for (const f of findings) {
    const key = `${f.code}|${f.program}|${f.category}`;
    const prev = seen.get(key);
    if (!prev || (prev.role !== "primary" && f.role === "primary")) seen.set(key, f);
  }
  return [...seen.values()];
}

function findingCard(f, state) {
  return el("div", { class: "card" },
    el("div", { class: "card-head" },
      f.code ? el("span", { class: "code" }, f.code) : null,
      paBadge(f, state),
      el("span", { class: "cat" }, f.category)),
    el("dl", { class: "facts" },
      el("div", null, el("dt", null, "Program"), el("dd", null, [f.program, f.role].filter(Boolean).join(" · "))),
      el("div", null, el("dt", null, appliesLabel(state)), el("dd", null, appliesText(f.applies_in_state, state))),
      el("div", null, el("dt", null, "In effect on date of service"), el("dd", null, f.in_effect ? "Yes" : "No")),
      f.policy_refs ? el("div", null, el("dt", null, "Governing policy"), el("dd", null, f.policy_refs)) : null,
      f.source ? el("div", null, el("dt", null, "Source"), el("dd", null, f.source)) : null));
}

function findingsTable(rows, state) {
  return el("div", { class: "table-wrap" },
    el("table", null,
      el("thead", null, el("tr", null,
        ["Code", "Program", "Role", "Prior auth", appliesLabel(state), "In effect", "Source"]
          .map((h) => el("th", { scope: "col" }, h)))),
      el("tbody", null, rows.map((f) => el("tr", null,
        el("td", { class: "mono" }, f.code),
        el("td", null, f.program),
        el("td", null, f.role),
        el("td", null, f.requires_prior_auth ? el("strong", { class: "req" }, "Required") : "No"),
        el("td", null, appliesText(f.applies_in_state, state)),
        el("td", null, f.in_effect ? "Yes" : "No"),
        el("td", null, f.source || ""))))));
}

function renderFindings(findings, state) {
  const list = dedupeFindings(findings || []);
  if (!list.length) return null;
  const categories = list.filter((f) => !f.code);
  const codes = list.filter((f) => f.code);
  const box = el("div", { class: "a" });
  categories.forEach((f) => box.append(findingCard(f, state)));
  if (codes.length === 1) box.append(findingCard(codes[0], state));
  else if (codes.length > 1) box.append(findingsTable(codes, state));
  return box;
}

function renderSources(citations, citeIds) {
  if (!citations || !citations.length) return null;
  return el("div", { class: "sources" }, citations.map((c) => {
    const link = /^https:\/\//.test(c.url || "")
      ? el("a", { href: c.url, target: "_blank", rel: "noopener noreferrer" }, "Open on cms.gov") : null;
    const meta = [c.doc_id, c.section, c.effective_date && `effective ${c.effective_date}`].filter(Boolean).join(" · ");
    return el("div", { class: "src", id: citeIds[c.index] },
      el("div", { class: "src-head" },
        el("span", { class: "src-n" }, `[${c.index}]`),
        el("span", { class: "src-title" }, c.title || c.doc_id)),
      el("div", { class: "src-meta" }, meta),
      link);
  }));
}

function metaRow(data) {
  const label = data.status === "no_answer" ? "no_answer" : data.route;
  return el("div", { class: "meta" },
    label ? el("span", { class: `chip chip-${label}` }, label) : null,
    data.cached ? el("span", { class: "chip chip-cached" }, "cached") : null,
    el("span", null, fmtMs(data.gateway_latency_ms)),
    data.request_id ? el("span", { class: "rid", title: "X-Request-ID" }, `req ${data.request_id}`) : null);
}

function renderAnswer(slot, data) {
  turn += 1;
  const citeIds = {};
  (data.citations || []).forEach((c) => { citeIds[c.index] = `t${turn}-src${c.index}`; });

  const parts = [metaRow(data)];
  if (data.status === "no_answer") {
    parts.push(el("div", { class: "refusal" }, data.answer));
  } else if (data.status && data.status !== "success") {
    parts.push(el("div", { class: "error" }, data.answer || `The engine returned status "${data.status}".`));
  } else {
    parts.push(renderAnswerText(data.answer, citeIds));
    parts.push(renderFindings(data.code_findings, data.state));
    parts.push(renderSources(data.citations, citeIds));
  }
  slot.replaceChildren(...parts.filter(Boolean));
  if (data.data_as_of) $("data-as-of").textContent = `Data as of ${data.data_as_of} · CMS MCD · OPD · WISeR`;
}

function renderError(slot, message, requestId) {
  slot.replaceChildren(el("div", { class: "error" }, message,
    requestId ? el("div", { class: "rid mono err-rid" }, `request ${requestId}`) : null));
}

// ---------- sending ----------

async function ask(question) {
  question = question.trim();
  if (!question || busy) return;
  busy = true;
  $("send").disabled = true;
  if ($("empty")) $("empty").hidden = true;

  const thread = $("thread");
  thread.append(el("div", { class: "q" }, question));
  const slot = el("div", { class: "a" },
    el("span", { class: "typing", role: "status" }, el("i"), el("i"), el("i"), " Searching CMS documents…"));
  thread.append(slot);
  scrollToBottom();

  const body = { question, session_id: sessionId };
  if ($("state").value) body.state = $("state").value;
  if ($("dos").value) body.date_of_service = $("dos").value;

  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), REQUEST_TIMEOUT_MS);
  try {
    const res = await fetch("/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: ctrl.signal,
    });
    let data = null;
    try { data = await res.json(); } catch (_) { /* non-JSON error page */ }
    if (!res.ok) {
      const msg = res.status === 429 ? "Too many requests. Wait a moment and try again."
        : (data && data.error) || `Request failed (HTTP ${res.status}).`;
      renderError(slot, msg, data && data.request_id);
    } else if (!data) {
      renderError(slot, "The gateway returned an unreadable response.");
    } else {
      renderAnswer(slot, data);
    }
  } catch (err) {
    renderError(slot, err.name === "AbortError" ? "The request timed out." : "Could not reach the gateway.");
  } finally {
    clearTimeout(timer);
    busy = false;
    $("send").disabled = false;
    scrollToBottom();
  }
}

// ---------- health ----------

async function checkHealth() {
  let ok = false;
  try {
    const res = await fetch("/healthz", { cache: "no-store" });
    ok = res.ok;
  } catch (_) { ok = false; }
  $("health-dot").className = "dot " + (ok ? "dot-ok" : "dot-down");
  $("health-text").textContent = ok ? "Engine online" : "Engine unavailable";
}

// ---------- wiring ----------

document.addEventListener("DOMContentLoaded", () => {
  const sel = $("state");
  sel.append(el("option", { value: "" }, "Any state"));
  STATES.forEach((s) => sel.append(el("option", { value: s }, s)));
  $("dos").value = todayISO();

  const q = $("question");
  $("composer").addEventListener("submit", (e) => {
    e.preventDefault();
    const text = q.value;
    q.value = "";
    ask(text);
  });
  q.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      $("composer").requestSubmit();
    }
  });
  document.querySelectorAll(".sample").forEach((b) =>
    b.addEventListener("click", () => ask(b.textContent)));
  $("new-session").addEventListener("click", startSession);

  startSession();
  checkHealth();
  setInterval(checkHealth, 20000);
});
