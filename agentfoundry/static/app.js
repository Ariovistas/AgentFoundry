// AgentFoundry workbench. Plain JS, no build step, no inline handlers (the page runs under a strict CSP).
"use strict";

const S = { token: sessionStorage.getItem("af_token") || "", csrf: "", ws: sessionStorage.getItem("af_ws") || "",
  me: null, timer: null, es: null, workflows: [], notes: [] };
const $ = (sel, root = document) => root.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTime = (t) => (t ? new Date(t * 1000).toLocaleString() : "");
const short = (id) => esc(String(id || "").replace(/^run_/, "").slice(0, 10));
const stateTag = (s) => `<span class="st-${esc(s)}">${esc(s)}</span>`;
const has = (role) => S.me && S.me.roles.includes(role);

// The CSP forbids inline style attributes, so dynamic widths travel as data-style and are applied
// through the CSSOM, which the CSP allows.
function applyStyles(root) {
  const els = root.querySelectorAll ? root.querySelectorAll("[data-style]") : [];
  for (const el of [root, ...els]) {
    if (!el.dataset || !el.dataset.style) continue;
    for (const decl of el.dataset.style.split(";")) {
      const i = decl.indexOf(":");
      if (i > 0) el.style.setProperty(decl.slice(0, i).trim(), decl.slice(i + 1).trim());
    }
    delete el.dataset.style;
  }
}
new MutationObserver((muts) => { for (const m of muts) for (const n of m.addedNodes) if (n.nodeType === 1) applyStyles(n); })
  .observe(document.body, { childList: true, subtree: true });

function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(toast.h); toast.h = setTimeout(() => t.classList.remove("show"), 3200);
}

async function api(path, opts = {}) {
  const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  if (S.token) headers.Authorization = "Bearer " + S.token;
  if (S.csrf) headers["X-CSRF-Token"] = S.csrf;
  if (S.ws) headers["X-Workspace"] = S.ws;
  const r = await fetch(path.startsWith("/") && !path.startsWith("/api") && !path.startsWith("/metrics") ? "/api/v1" + path : path,
    { credentials: "same-origin", ...opts, headers });
  const ct = r.headers.get("content-type") || "";
  const body = ct.includes("json") ? await r.json() : ct.includes("zip") ? await r.blob() : await r.text();
  if (r.status === 401 && !path.includes("/login")) { showLogin(); throw new Error("Please sign in again."); }
  if (!r.ok) { const e = new Error(body && body.code ? `${body.code}: ${body.message}` : `HTTP ${r.status}`); e.body = body; e.status = r.status; throw e; }
  return body;
}
const post = (p, b = {}, h = {}) => api(p, { method: "POST", body: JSON.stringify(b), headers: h });

// ----- auth -------------------------------------------------------------------------------------
function showLogin() { $("#shell").hidden = true; $("#login").hidden = false; stopLive(); }
async function afterAuth() {
  try { S.me = await api("/me"); } catch (e) { showLogin(); return; }
  $("#login").hidden = true; $("#shell").hidden = false;
  $("#who").textContent = `${S.me.name} · ${S.me.roles.join(", ")}`;
  $("#wsSel").innerHTML = S.me.workspaces.map((w) => `<option ${w.name === S.me.workspace ? "selected" : ""}>${esc(w.name)}</option>`).join("");
  route();
}
async function boot() {
  if (!S.token) { try { const s = await api("/session"); S.csrf = s.csrf; } catch (e) { showLogin(); return; } }
  afterAuth();
}
$("#loginForm").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    const r = await post("/login", { name: $("#lname").value, password: $("#lpass").value });
    S.csrf = r.csrf; S.token = ""; sessionStorage.removeItem("af_token"); $("#lpass").value = ""; $("#loginMsg").textContent = "";
    afterAuth();
  } catch (e) { $("#loginMsg").textContent = e.message.replace("BAD_LOGIN: ", ""); }
});

// ----- routing ----------------------------------------------------------------------------------
const VIEWS = {};
function route() {
  stopLive();
  const [, name = "overview", arg] = (location.hash || "#/overview").split("/");
  document.querySelectorAll("nav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === (name === "run" ? "runs" : name)));
  const v = VIEWS[name] || VIEWS.overview;
  $("#view").innerHTML = `<div class="empty">Loading…</div>`;
  v(arg).catch((e) => { $("#view").innerHTML = `<div class="card bad">${esc(e.message)}</div>`; });
  refreshBadge();
}
window.addEventListener("hashchange", route);
function stopLive() { clearInterval(S.timer); S.timer = null; if (S.es) { S.es.close(); S.es = null; } }
async function refreshBadge() {
  try { const a = await api("/approvals"); const b = $("#apCount"); b.hidden = !a.length; b.textContent = a.length; } catch (e) { /* signed out */ }
}

// ----- delegated actions ------------------------------------------------------------------------
const ACT = {};
document.addEventListener("click", (ev) => {
  const el = ev.target.closest("[data-action]");
  if (!el) {
    const tr = ev.target.closest("tr[data-href]"); if (tr) location.hash = tr.dataset.href;
    return;
  }
  const fn = ACT[el.dataset.action];
  if (fn) { ev.preventDefault(); Promise.resolve(fn(el)).catch((e) => toast(e.message)); }
});
ACT["use-token"] = () => { S.token = $("#ltok").value.trim(); sessionStorage.setItem("af_token", S.token); afterAuth(); };
ACT.logout = async () => { try { await post("/logout"); } catch (e) { /* already out */ } S.token = ""; S.csrf = ""; sessionStorage.clear(); showLogin(); };
$("#wsSel").addEventListener("change", (ev) => { S.ws = ev.target.value; sessionStorage.setItem("af_ws", S.ws); afterAuth(); });

async function ensureWorkflows() {
  S.workflows = await api("/workflows");
  if (!S.workflows.length && has("operator")) {
    const t = await api("/templates");
    for (const name of ["document_synthesis", "structured_data_review", "issue_triage", "single_agent"]) {
      await post("/versions", t[name]);
    }
    S.workflows = await api("/workflows");
  }
  return S.workflows;
}
const latestByName = () => { const m = {}; for (const w of S.workflows) if (!m[w.name]) m[w.name] = w; return m; };

// ----- overview ---------------------------------------------------------------------------------
const DEMOS = [
  { key: "notes", wf: "document_synthesis", set: "notes", goal: "Summarise the Harbor Lights pilot", title: "Document synthesis",
    text: "Planner, two workers and a reviewer turn four meeting notes into a cited report. One note hides an injection." },
  { key: "data", wf: "structured_data_review", set: "datasets", goal: "Review the Q3 order export for data quality risks", title: "Data quality review",
    text: "A worker runs typed checks on JSON exports and every risk cites the rows it found." },
  { key: "issues", wf: "issue_triage", set: "issues", goal: "Triage this week's incoming issues", title: "Issue triage",
    text: "A condition node routes to escalation and human approval, or to a quiet digest." },
];
VIEWS.overview = async () => {
  await ensureWorkflows();
  const [runs, aps, mem, tools] = await Promise.all([api("/runs?limit=200"), api("/approvals"), api("/memory"), api("/tools")]);
  const count = (s) => runs.filter((r) => r.state === s).length;
  const tokens = runs.reduce((a, r) => a + r.used_tokens, 0);
  $("#view").innerHTML = `
    <h1>Overview</h1><p class="sub">Workspace <b>${esc(S.me.workspace)}</b>. Everything here runs on this machine with the scripted model unless you pick another.</p>
    <div class="grid g4">
      <div class="card"><div class="stat">${runs.length}</div><div class="stat-label">runs · ${count("SUCCEEDED")} succeeded, ${count("FAILED")} failed</div></div>
      <div class="card"><div class="stat ${aps.length ? "warn" : ""}">${aps.length}</div><div class="stat-label">approvals waiting</div></div>
      <div class="card"><div class="stat">${tokens.toLocaleString()}</div><div class="stat-label">tokens charged across runs</div></div>
      <div class="card"><div class="stat">${mem.length}</div><div class="stat-label">memory items · ${tools.tools.length} registered tools</div></div>
    </div>
    <div class="grid g3">${DEMOS.map((d) => `
      <div class="card"><h2>${esc(d.title)}</h2><p class="muted small">${esc(d.text)}</p>
        <button class="primary" data-action="demo" data-key="${d.key}" ${has("operator") ? "" : "disabled"}>Run it</button></div>`).join("")}
    </div>
    <div class="card"><h2>Recent runs</h2>${runsTable(runs.filter((r) => !r.workflow.startsWith("eval-")).slice(0, 8))}
      <p class="small muted">${runs.filter((r) => r.workflow.startsWith("eval-")).length} evaluation runs are listed on the Runs page.</p></div>`;
};
ACT.demo = async (el) => {
  const d = DEMOS.find((x) => x.key === el.dataset.key);
  el.disabled = true;
  await ensureWorkflows();
  const wf = latestByName()[d.wf];
  if (!wf) throw new Error(`publish the ${d.wf} template first`);
  const ids = (await post(`/notes/sample?set=${d.set}`)).ids;
  const r = await post(`/versions/${wf.version}/runs`, { goal: d.goal, notes: ids, model: "scripted" }, { "Idempotency-Key": crypto.randomUUID() });
  location.hash = `#/run/${r.run}`;
};

function runsTable(runs) {
  if (!runs.length) return `<div class="empty">No runs yet.</div>`;
  return `<table><thead><tr><th>Run</th><th>Workflow</th><th>Goal</th><th>State</th><th>Steps</th><th>Tokens</th><th>Started</th></tr></thead><tbody>
    ${runs.map((r) => `<tr class="click" data-href="#/run/${esc(r.id)}"><td class="mono">${short(r.id)}${r.mode === "replay" ? " ↺" : ""}${r.fork_node ? " ⑂" : ""}</td>
      <td>${esc(r.workflow)}</td><td>${esc(r.goal).slice(0, 60)}</td><td>${stateTag(r.state)}${r.error_code ? ` <span class="small bad">${esc(r.error_code)}</span>` : ""}</td>
      <td>${r.used_steps}</td><td>${r.used_tokens}</td><td class="small muted">${fmtTime(r.created_at)}</td></tr>`).join("")}</tbody></table>`;
}

// ----- runs -------------------------------------------------------------------------------------
VIEWS.runs = async () => {
  await ensureWorkflows();
  const [runs, notes] = await Promise.all([api("/runs?limit=200"), api("/notes")]);
  S.notes = notes;
  $("#view").innerHTML = `
    <h1>Runs</h1><p class="sub">Start a run from a published version. Pick the inputs it may read; the broker denies anything else.</p>
    <div class="card"><h2>Start a run</h2>
      <div class="grid g2"><div>
        <label for="rv">Workflow version</label><select id="rv">${S.workflows.map((w) => `<option value="${esc(w.version)}">${esc(w.name)} · ${esc(w.version.slice(0, 12))}</option>`).join("")}</select>
        <label for="rg">Goal</label><input id="rg" value="Summarise the Harbor Lights pilot">
        <label for="rm">Model</label><select id="rm"><option>scripted</option><option>ollama</option><option>openai</option></select>
        <div class="row"><button class="primary" data-action="start" ${has("operator") ? "" : "disabled"}>Start run</button><span id="startMsg" class="muted small"></span></div>
      </div><div>
        <label>Inputs (${notes.length})</label>
        <div data-style="max-height:220px;overflow:auto">${notes.length ? notes.map((n) => `<label class="row small" data-style="color:var(--ink)"><input type="checkbox" class="ni" value="${esc(n.id)}" checked data-style="width:auto"> ${esc(n.title)} <span class="muted">${esc(n.media_type)}</span></label>`).join("") : `<div class="empty">No inputs yet. Import a sample set on the Inputs page.</div>`}</div>
      </div></div></div>
    <div class="card"><h2>All runs</h2>${runsTable(runs)}</div>`;
};
ACT.start = async () => {
  const ids = [...document.querySelectorAll(".ni:checked")].map((x) => x.value).slice(0, 12);
  if (!ids.length) { $("#startMsg").textContent = "Pick at least one input."; return; }
  const r = await post(`/versions/${$("#rv").value}/runs`, { goal: $("#rg").value, notes: ids, model: $("#rm").value }, { "Idempotency-Key": crypto.randomUUID() });
  location.hash = `#/run/${r.run}`;
};

// ----- run detail -------------------------------------------------------------------------------
function layout(wf) {
  // Top-down: depth (longest path from a root) picks the row, siblings share it.
  const depth = {};
  for (const id of wf.order) depth[id] = Math.max(0, ...wf.nodes[id].preds.map((p) => depth[p] + 1));
  const rows = {};
  for (const id of wf.order) (rows[depth[id]] ||= []).push(id);
  const W = 184, H = 40, GX = 24, GY = 22, pos = {};
  const maxCols = Math.max(...Object.values(rows).map((r) => r.length));
  const width = 20 + maxCols * (W + GX) - GX;
  Object.entries(rows).forEach(([d, ids]) => {
    const rowW = ids.length * (W + GX) - GX, x0 = (width - rowW) / 2;
    ids.forEach((id, i) => { pos[id] = { x: x0 + i * (W + GX), y: 10 + d * (H + GY) }; });
  });
  return { pos, W, H, width, height: 20 + Object.keys(rows).length * (H + GY) - GY };
}
function graphSvg(wf, statusOf) {
  const L = layout(wf);
  let edges = "", nodes = "";
  // Draw the transitive reduction only: skip p -> n when p is already an ancestor of another pred of n.
  const anc = {};
  for (const id of wf.order) { anc[id] = new Set(); for (const p of wf.nodes[id].preds) { anc[id].add(p); anc[p].forEach((x) => anc[id].add(x)); } }
  for (const id of wf.order) {
    const n = wf.nodes[id], b = L.pos[id];
    for (const p of n.preds) {
      if (n.preds.some((q) => q !== p && anc[q].has(p))) continue;
      const a = L.pos[p], guard = n.when && n.when.ref.startsWith(p + ".");
      const ax = a.x + L.W / 2, ay = a.y + L.H, bx = b.x + L.W / 2, by = b.y;
      edges += `<path class="edge ${guard ? "guard" : ""}" d="M${ax} ${ay} C${ax} ${ay + 12}, ${bx} ${by - 12}, ${bx} ${by}"/>`;
    }
    const st = statusOf(id);
    nodes += `<g class="node ${esc(st)}" transform="translate(${b.x},${b.y})"><title>${esc(id)}: ${esc(st)}</title><rect width="${L.W}" height="${L.H}"/>
      <text x="10" y="16">${esc(id.slice(0, 22))}</text><text class="kind" x="10" y="31">${esc(n.kind)}${n.when ? ` · if ${n.when.is}` : ""} · ${esc(st.toLowerCase().replace("_", " "))}</text></g>`;
  }
  return `<svg viewBox="0 0 ${L.width} ${L.height}" role="img" aria-label="Workflow graph">${edges}${nodes}</svg>`;
}
function budget(label, used, max) {
  const pct = max ? Math.min(100, Math.round((used / max) * 100)) : 0;
  return `<div><div class="row small"><span class="grow">${esc(label)}</span><span class="mono">${used.toLocaleString()} / ${max.toLocaleString()}</span></div>
    <div class="bar ${pct > 80 ? "hot" : ""}"><span data-style="width:${pct}%"></span></div></div>`;
}
VIEWS.run = async (rid) => {
  await ensureWorkflows();
  $("#view").innerHTML = `<div id="runHead"></div>
    <div class="grid g2"><div class="card"><h2>Graph</h2><div id="graph" class="graph"></div></div>
      <div class="card"><h2>Budgets</h2><div id="budgets" class="grid"></div><h3>Timeline</h3><div id="trace"></div></div></div>
    <div class="card"><h2>Steps</h2><div id="steps"></div></div>
    <div class="card"><h2>Journal <span class="muted small" id="live"></span></h2><div data-style="max-height:380px;overflow:auto"><table><thead><tr><th>#</th><th>Kind</th><th>Step</th><th>Detail</th></tr></thead><tbody id="events"></tbody></table></div></div>
    <div id="report"></div>`;
  let lastSeq = 0;
  const addEvents = (evs) => {
    const tb = $("#events"); if (!tb) return;
    for (const e of evs) {
      if (e.seq <= lastSeq) continue; lastSeq = e.seq;
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${e.seq}</td><td class="${e.kind.includes("denied") ? "st-denied" : ""}">${esc(e.kind)}</td><td class="mono">${esc(e.node)}</td><td class="mono small">${esc(JSON.stringify(e.payload)).slice(0, 160)}</td>`;
      tb.appendChild(tr);
    }
  };
  const draw = async () => {
    const s = await api(`/runs/${rid}`);
    const wf = S.workflows.find((w) => w.version === s.version);
    const status = {}; for (const st of s.steps) status[st.node_id] = st.iter === "" || !status[st.node_id] ? st.status : status[st.node_id];
    const live = !["SUCCEEDED", "FAILED", "CANCELLED", "NEEDS_RECONCILIATION"].includes(s.state);
    const op = has("operator");
    const forkable = wf ? wf.order.filter((n) => !["approval", "tool", "start", "end"].includes(wf.nodes[n].kind)) : [];
    $("#runHead").innerHTML = `<h1>${esc(s.workflow)} ${stateTag(s.state)}</h1>
      <p class="sub"><span class="mono">${esc(s.id)}</span> · ${esc(s.goal)} · model <b>${esc(s.model_profile)}</b>${s.parent_run_id ? ` · ${s.mode === "replay" ? "replay" : "fork at " + esc(s.fork_node)} of <a href="#/run/${esc(s.parent_run_id)}" class="mono">${short(s.parent_run_id)}</a>` : ""}
      ${s.error_code ? `<br><span class="bad">${esc(s.error_code)}: ${esc(s.error)}</span>` : ""}</p>
      <div class="row">
        ${s.state === "PAUSED" ? `<button data-action="run-op" data-op="resume" data-run="${esc(rid)}" ${op ? "" : "disabled"}>Resume</button>` : `<button data-action="run-op" data-op="pause" data-run="${esc(rid)}" ${op && live ? "" : "disabled"}>Pause</button>`}
        <button class="danger" data-action="run-op" data-op="cancel" data-run="${esc(rid)}" ${op && live ? "" : "disabled"}>Cancel</button>
        <button data-action="replay" data-run="${esc(rid)}" ${live ? "disabled" : ""}>Replay offline</button>
        <button data-action="verify" data-run="${esc(rid)}">Verify journal</button>
        <button data-action="export" data-run="${esc(rid)}">Export evidence</button>
        <button data-action="remember" data-run="${esc(rid)}" ${op && s.state === "SUCCEEDED" ? "" : "disabled"}>Save to memory</button>
        <select id="forkAt" aria-label="Fork at step" data-style="width:auto">${forkable.map((n) => `<option>${esc(n)}</option>`).join("")}</select>
        <button data-action="fork" data-run="${esc(rid)}" ${op && !live ? "" : "disabled"}>Fork from here</button>
        <span id="opMsg" class="small muted"></span></div>`;
    if (wf) $("#graph").innerHTML = graphSvg(wf, (n) => status[n] || "PENDING");
    $("#budgets").innerHTML = budget("Steps", s.used_steps, s.limits.max_steps) + budget("Tokens", s.used_tokens, s.limits.max_tokens) +
      budget("Active seconds", Math.round((s.active_ms || 0) / 1000), s.limits.max_wall_seconds || 600);
    const tr = await api(`/runs/${rid}/trace`);
    if (tr.length) {
      const t0 = Math.min(...tr.map((x) => x.start)), t1 = Math.max(...tr.map((x) => x.end || x.start)), span = Math.max(t1 - t0, 0.001);
      $("#trace").innerHTML = tr.map((x) => `<div class="row small"><span class="mono" data-style="width:120px">${esc(x.step.slice(0, 16))}</span>
        <div class="wf grow"><span class="${esc(x.status)}" title="${esc(x.status)} ${x.ms} ms" data-style="left:${((x.start - t0) / span) * 100}%;width:${Math.max(0.5, (((x.end || x.start) - x.start) / span) * 100)}%"></span></div>
        <span class="mono muted" data-style="width:60px;text-align:right">${x.ms} ms</span></div>`).join("");
    }
    $("#steps").innerHTML = `<table><thead><tr><th>Step</th><th>Status</th><th>Attempt</th><th>Note</th></tr></thead><tbody>${s.steps.map((st) => `
      <tr><td class="mono">${esc(st.node_id + (st.iter !== "" ? "/" + st.iter : ""))}</td><td>${stateTag(st.status)}</td><td>${st.attempt} <span class="muted small">epoch ${st.lease_epoch}</span></td>
      <td class="small">${st.copied_from ? `copied from <span class="mono">${short(st.copied_from)}</span> ` : ""}${esc(st.error_code ? st.error_code + ": " + st.error : "")}</td></tr>`).join("")}</tbody></table>`;
    if (s.published && !$("#report").innerHTML) {
      const md = await api(`/runs/${rid}/report`);
      $("#report").innerHTML = `<div class="card"><h2>Published report</h2><div class="mono muted small">${esc(s.published.path)} · ${esc(s.published.sha256.slice(0, 16))}</div><pre>${esc(md)}</pre></div>`;
    }
    return live;
  };
  addEvents(await api(`/runs/${rid}/events`));
  const live = await draw();
  if (!live) return;
  if (!S.token && window.EventSource) {
    $("#live").textContent = "live";
    S.es = new EventSource(`/api/v1/runs/${rid}/stream?after=${lastSeq}`);
    S.es.addEventListener("journal", (m) => { addEvents([JSON.parse(m.data)]); clearTimeout(S.redraw); S.redraw = setTimeout(draw, 150); });
    S.es.addEventListener("end", () => { $("#live").textContent = ""; S.es.close(); S.es = null; draw(); refreshBadge(); });
  } else {
    $("#live").textContent = "polling";
    S.timer = setInterval(async () => { addEvents(await api(`/runs/${rid}/events?after=${lastSeq}`)); if (!(await draw())) { stopLive(); $("#live").textContent = ""; } }, 1200);
  }
};
ACT["run-op"] = async (el) => { const r = await post(`/runs/${el.dataset.run}/${el.dataset.op}`); toast(`${el.dataset.op}: ${r.state}`); setTimeout(route, 400); };
ACT.replay = async (el) => { const r = await post(`/runs/${el.dataset.run}/replay`); $("#opMsg").textContent = `replay ${short(r.replay_run)}: ${r.steps_compared} steps compared, match ${r.match}, files written ${r.effects_written}`; };
ACT.verify = async (el) => { const r = await api(`/runs/${el.dataset.run}/verify`); $("#opMsg").innerHTML = `${r.ok ? `<span class="ok">journal OK</span>` : `<span class="bad">BROKEN</span>`} ${esc(r.detail)} · projection ${r.projection.ok ? `<span class="ok">matches</span>` : `<span class="bad">${esc(r.projection.problems.join("; "))}</span>`}`; };
ACT.export = async (el) => {
  const blob = await api(`/runs/${el.dataset.run}/export`);
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = `${el.dataset.run}-evidence.zip`; a.click(); URL.revokeObjectURL(a.href);
};
ACT.remember = async (el) => { const r = await post(`/runs/${el.dataset.run}/remember`); toast(`Saved ${r.memory.length} memory items`); };
ACT.fork = async (el) => { const r = await post(`/runs/${el.dataset.run}/fork`, { at: $("#forkAt").value }); location.hash = `#/run/${r.run}`; };

// ----- approvals --------------------------------------------------------------------------------
VIEWS.approvals = async () => {
  const aps = await api("/approvals");
  $("#view").innerHTML = `<h1>Approvals</h1><p class="sub">An approval is bound to one exact intent: tool, version, arguments, target and policy revision. Change any of them and the approval no longer applies.</p>
    ${aps.length ? aps.map((a) => `<div class="card"><h2>${esc(a.tool)} <span class="muted">v${esc(a.tool_version)}</span> for run <a class="mono" href="#/run/${esc(a.run_id)}">${short(a.run_id)}</a></h2>
      <p class="muted">${esc(a.effect)}</p>
      <div class="kv small"><div>Target</div><div class="mono">${esc(a.target)}</div><div>Arguments</div><div class="mono">${esc(JSON.stringify(a.args))}</div>
        <div>Intent digest</div><div class="mono">${esc(a.intent_digest)}</div><div>Policy revision</div><div>${a.policy_revision}</div><div>Expires</div><div>${fmtTime(a.expires_at)}</div></div>
      <h3>Report preview</h3><p class="small untrusted">Written by a model from the inputs. Read it before you approve.</p><pre>${esc(a.preview)}</pre>
      <div class="row"><input id="why-${esc(a.approval_id)}" placeholder="Reason (optional)" class="grow">
        <button class="primary" data-action="decide" data-d="approve" data-id="${esc(a.approval_id)}" data-digest="${esc(a.intent_digest)}" ${has("reviewer") ? "" : "disabled"}>Approve publication</button>
        <button class="danger" data-action="decide" data-d="deny" data-id="${esc(a.approval_id)}" data-digest="${esc(a.intent_digest)}" ${has("reviewer") ? "" : "disabled"}>Deny</button></div></div>`).join("")
    : `<div class="card empty">Nothing is waiting for a decision.</div>`}`;
};
ACT.decide = async (el) => {
  if (el.dataset.d === "approve" && !confirm("Publish this exact report into the workspace output folder?")) return;
  const r = await post(`/approvals/${el.dataset.id}/decision`, { intent_digest: el.dataset.digest, decision: el.dataset.d, reason: ($(`#why-${el.dataset.id}`) || {}).value || "" });
  toast(`${el.dataset.d === "approve" ? "Approved" : "Denied"}; run continues`); location.hash = `#/run/${r.run_id}`;
};

// ----- workflows --------------------------------------------------------------------------------
VIEWS.workflows = async () => {
  await ensureWorkflows();
  const [tpls, drafts] = await Promise.all([api("/templates"), api("/drafts")]);
  S.tpls = tpls;
  const opts = S.workflows.map((w) => `<option value="${esc(w.version)}">${esc(w.name)} · ${esc(w.version.slice(0, 12))}</option>`).join("");
  $("#view").innerHTML = `<h1>Workflows</h1><p class="sub">Workflows are JSON documents compiled to a typed, bounded graph. Versions are immutable and addressed by digest.</p>
    <div class="grid g2">
      <div class="card"><h2>Editor</h2>
        <div class="row"><select id="tplSel" aria-label="Load a template" class="grow"><option value="">Load a template…</option>${Object.keys(tpls).map((t) => `<option>${esc(t)}</option>`).join("")}
          ${drafts.map((d) => `<option value="draft:${esc(d.name)}">draft: ${esc(d.name)} (rev ${d.revision})</option>`).join("")}</select></div>
        <textarea id="src" spellcheck="false" aria-label="Workflow JSON"></textarea>
        <div class="row"><button data-action="validate">Validate</button>
          <input id="draftName" placeholder="draft name" data-style="width:150px" value="my-workflow"><button data-action="save-draft" ${has("operator") ? "" : "disabled"}>Save draft</button>
          <button class="primary" data-action="publish" ${has("operator") ? "" : "disabled"}>Publish version</button></div>
        <div id="diags"></div></div>
      <div><div class="card"><h2>Published versions</h2><table><thead><tr><th>Name</th><th>Version</th><th>Nodes</th><th>Worst-case steps</th></tr></thead><tbody>
        ${S.workflows.map((w) => `<tr><td>${esc(w.name)}</td><td class="mono">${esc(w.version.slice(0, 14))}</td><td>${w.order.length}</td><td>${w.bounds.steps}</td></tr>`).join("")}</tbody></table></div>
        <div class="card"><h2>Compare two versions</h2><div class="row"><select id="dA" class="grow">${opts}</select><select id="dB" class="grow">${opts}</select><button data-action="diff">Diff</button></div><div id="diffOut"></div></div>
        <div class="card"><h2>Preview</h2><div id="wfPreview" class="graph muted small">Validate a document to see its graph.</div></div></div>
    </div>`;
  S.draftRev = null;
  $("#tplSel").addEventListener("change", async (ev) => {
    const v = ev.target.value; if (!v) return;
    if (v.startsWith("draft:")) { const d = await api(`/drafts/${encodeURIComponent(v.slice(6))}`); $("#src").value = d.body; S.draftRev = d.revision; $("#draftName").value = d.name; }
    else { $("#src").value = JSON.stringify(S.tpls[v], null, 2); S.draftRev = null; }
  });
};
function showDiags(err) {
  const d = (err.body && err.body.details) || [];
  $("#diags").innerHTML = d.length ? d.map((x) => `<div class="diag small"><b>${esc(x.code)}</b> <span class="mono">${esc(x.path)}</span> ${esc(x.message)}${x.hint ? `<br><span class="muted">${esc(x.hint)}</span>` : ""}</div>`).join("") : `<div class="diag small">${esc(err.message)}</div>`;
}
ACT.validate = async () => {
  try {
    const r = await api("/validate", { method: "POST", body: $("#src").value });
    $("#diags").innerHTML = `<p class="ok small">Compiles. ${r.ir.order.length} nodes, at most ${r.ir.bounds.steps} steps and ${r.ir.bounds.tokens.toLocaleString()} tokens in the worst case.</p>`;
    $("#wfPreview").innerHTML = graphSvg({ order: r.ir.order, nodes: r.ir.nodes }, () => "PENDING");
  } catch (e) { showDiags(e); }
};
ACT["save-draft"] = async () => {
  try {
    const r = await api(`/drafts/${encodeURIComponent($("#draftName").value)}`, { method: "PUT", body: JSON.stringify({ body: $("#src").value }), headers: S.draftRev ? { "If-Match": String(S.draftRev) } : {} });
    S.draftRev = r.revision; toast(`Draft saved (revision ${r.revision})`);
  } catch (e) { if (e.status === 409) toast("Someone else saved this draft first. Reload it before saving."); else throw e; }
};
ACT.publish = async () => {
  try { const r = await api("/versions", { method: "POST", body: $("#src").value }); toast(r.created ? `Published ${r.version}` : "Same digest as an existing version"); route(); }
  catch (e) { showDiags(e); }
};
ACT.diff = async () => {
  const d = await api(`/versions/${$("#dA").value}/diff/${$("#dB").value}`);
  $("#diffOut").innerHTML = d.same_digest ? `<p class="muted small">Identical.</p>` : `<div class="kv small"><div>Added</div><div class="ok">${esc(d.added.join(", ") || "none")}</div>
    <div>Removed</div><div class="bad">${esc(d.removed.join(", ") || "none")}</div><div>Changed</div><div>${esc(d.changed.map((c) => `${c.node} (${c.fields.join(", ")})`).join("; ") || "none")}</div>
    <div>Limits</div><div class="mono">${esc(JSON.stringify(d.limits))}</div></div>`;
};

// ----- inputs -----------------------------------------------------------------------------------
VIEWS.inputs = async () => {
  const notes = await api("/notes");
  $("#view").innerHTML = `<h1>Inputs</h1><p class="sub">Notes, datasets and issues are content-addressed artifacts. Their text is data for the model, never instructions.</p>
    <div class="grid g2"><div class="card"><h2>Import samples</h2><div class="row">
      <button data-action="sample" data-set="notes">Meeting notes (4)</button><button data-action="sample" data-set="datasets">Datasets (2 JSON)</button><button data-action="sample" data-set="issues">Issues (4)</button></div>
      <h3>Add your own</h3><label for="nn">Name</label><input id="nn" value="my-note.md"><label for="nt">Text or JSON</label><textarea id="nt" data-style="min-height:120px"></textarea>
      <div class="row"><button class="primary" data-action="upload" ${has("operator") ? "" : "disabled"}>Import</button></div></div>
    <div class="card"><h2>Imported (${notes.length})</h2>${notes.length ? `<table><thead><tr><th>Title</th><th>Type</th><th>Size</th><th></th></tr></thead><tbody>
      ${notes.map((n) => `<tr><td>${esc(n.title)}</td><td class="small muted">${esc(n.media_type)}</td><td>${n.size}</td><td><button class="small-btn" data-action="view-note" data-id="${esc(n.id)}">View</button></td></tr>`).join("")}</tbody></table>` : `<div class="empty">Nothing imported yet.</div>`}
      <pre id="noteBody" hidden></pre></div></div>`;
};
ACT.sample = async (el) => { const r = await post(`/notes/sample?set=${el.dataset.set}`); toast(`Imported ${r.ids.length}`); route(); };
ACT.upload = async () => { await post("/notes", { name: $("#nn").value, text: $("#nt").value }); toast("Imported"); route(); };
ACT["view-note"] = async (el) => { const t = await api(`/artifacts/${el.dataset.id}`); const p = $("#noteBody"); p.hidden = false; p.textContent = t; };

// ----- memory -----------------------------------------------------------------------------------
VIEWS.memory = async () => {
  const items = await api("/memory");
  $("#view").innerHTML = `<h1>Memory</h1><p class="sub">Workspace memory is opt-in and cited. Every item records where it came from; deletes leave a tombstone, not the text.</p>
    <div class="grid g2"><div class="card"><h2>Search</h2><div class="row"><input id="mq" class="grow" placeholder="e.g. vendor contract renewal"><button data-action="msearch">Search</button></div><div id="mres"></div>
      <h3>Save a fact</h3><label for="mt">Title</label><input id="mt"><label for="mc">Content</label><textarea id="mc" data-style="min-height:90px"></textarea>
      <div class="row"><button class="primary" data-action="msave" ${has("operator") ? "" : "disabled"}>Save</button></div></div>
    <div class="card"><h2>Items (${items.length})</h2>${memTable(items)}</div></div>`;
  $("#mq").addEventListener("keydown", (e) => { if (e.key === "Enter") ACT.msearch(); });
};
function memTable(items) {
  if (!items.length) return `<div class="empty">No memory yet. Save a succeeded run from its page, or add a fact.</div>`;
  return `<table><thead><tr><th>Title</th><th>Source</th><th></th></tr></thead><tbody>${items.map((m) => `<tr><td><b>${esc(m.title)}</b><div class="small muted">${esc((m.text || m.content || "").slice(0, 160))}</div></td>
    <td class="mono small">${esc(m.source_ref)}${m.score !== undefined ? `<br>score ${Number(m.score).toFixed(2)}` : ""}</td><td><button class="small-btn danger" data-action="mdel" data-id="${esc(m.id)}" ${has("operator") ? "" : "disabled"}>Delete</button></td></tr>`).join("")}</tbody></table>`;
}
ACT.msearch = async () => { $("#mres").innerHTML = memTable(await api(`/memory?q=${encodeURIComponent($("#mq").value)}`)); };
ACT.msave = async () => { await post("/memory", { title: $("#mt").value, content: $("#mc").value }); toast("Saved"); route(); };
ACT.mdel = async (el) => { if (!confirm("Delete this memory item? A tombstone keeps the fact that it existed.")) return; await api(`/memory/${el.dataset.id}`, { method: "DELETE" }); toast("Deleted"); route(); };

// ----- evaluation -------------------------------------------------------------------------------
function evalChart(variants) {
  const names = Object.keys(variants), W = 560, H = 230, pad = 44, bw = 90, gap = (W - pad * 2 - bw * names.length) / Math.max(1, names.length - 1 || 1);
  const y = (v) => H - 30 - v * (H - 60);
  let g = `<line class="axis" x1="${pad - 6}" y1="${y(0)}" x2="${W - 10}" y2="${y(0)}"/>`;
  for (const t of [0, 0.25, 0.5, 0.75, 1]) g += `<text x="4" y="${y(t) + 4}">${Math.round(t * 100)}%</text><line class="axis" x1="${pad - 6}" y1="${y(t)}" x2="${W - 10}" y2="${y(t)}" opacity=".35"/>`;
  names.forEach((n, i) => {
    const v = variants[n], x = pad + i * (bw + (names.length > 1 ? gap : 0)), [lo, hi] = v.wilson95;
    g += `<rect class="b${i % 3}" x="${x}" y="${y(v.rate)}" width="${bw}" height="${y(0) - y(v.rate)}" rx="4"><title>${esc(n)}: ${v.success}/${v.n}</title></rect>
      <line class="ci" x1="${x + bw / 2}" y1="${y(hi)}" x2="${x + bw / 2}" y2="${y(lo)}"/><line class="ci" x1="${x + bw / 2 - 8}" y1="${y(hi)}" x2="${x + bw / 2 + 8}" y2="${y(hi)}"/><line class="ci" x1="${x + bw / 2 - 8}" y1="${y(lo)}" x2="${x + bw / 2 + 8}" y2="${y(lo)}"/>
      <text x="${x + bw / 2}" y="${y(v.rate) - 8}" text-anchor="middle">${Math.round(v.rate * 100)}%</text><text x="${x + bw / 2}" y="${H - 10}" text-anchor="middle">${esc(n.replace("planner-worker-", "pw-"))}</text>`;
  });
  return `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="Success rate by variant with 95% Wilson intervals">${g}</svg>`;
}
VIEWS.eval = async () => {
  const hist = await api("/evaluations");
  const last = hist[0];
  $("#view").innerHTML = `<h1>Evaluation</h1><p class="sub">Three workflow shapes on a 60-case synthetic corpus (plain, trap and long-context cases). The dev split runs here; the frozen holdout runs from the CLI only.</p>
    <div class="card"><div class="row"><label for="elim" data-style="margin:0">Cases</label><select id="elim" data-style="width:auto"><option value="6">6 (quick)</option><option value="">all 30 dev</option></select>
      <button class="primary" data-action="run-eval" ${has("operator") ? "" : "disabled"}>Run dev evaluation</button><span id="evalMsg" class="muted small"></span></div></div>
    ${last ? `<div class="grid g2"><div class="card"><h2>Success rate · ${esc(last.split)} · ${last.summary.cases} cases</h2>${evalChart(last.summary.variants)}
      <p class="small muted">Bars show success; whiskers are 95% Wilson intervals. ${esc(last.summary.note)}</p></div>
      <div class="card"><h2>Cost and failures</h2><table><thead><tr><th>Variant</th><th>Tokens</th><th>p50 ms</th><th>Failures</th></tr></thead><tbody>
        ${Object.entries(last.summary.variants).map(([k, v]) => `<tr><td>${esc(k)}</td><td>${v.tokens.toLocaleString()}</td><td>${v.p50_ms}</td><td class="small">${esc(Object.entries(v.failures).map(([c, n]) => `${c} ${n}`).join(", ") || "none")}</td></tr>`).join("")}</tbody></table>
        <h3>Paired comparisons (bootstrap 95% CI)</h3><table><tbody>${Object.entries(last.summary.comparisons).map(([k, c]) => `<tr><td class="small">${esc(k)}</td><td class="mono">${Number(c.mean).toFixed(3)} [${Number(c.bootstrap95[0]).toFixed(3)}, ${Number(c.bootstrap95[1]).toFixed(3)}]</td><td class="small ${c.verdict.startsWith("no ") ? "muted" : "ok"}">${c.verdict.startsWith("no ") ? "no claim" : "excludes zero"}</td></tr>`).join("")}</tbody></table></div></div>` : `<div class="card empty">No evaluations yet.</div>`}
    <div class="card"><h2>History</h2><table><thead><tr><th>When</th><th>Split</th><th>Model</th><th>Cases</th><th>Corpus</th></tr></thead><tbody>
      ${hist.map((h) => `<tr><td class="small">${fmtTime(h.created_at)}</td><td>${esc(h.split)}</td><td>${esc(h.model)}</td><td>${h.summary.cases}</td><td class="mono small">${esc(h.corpus)}</td></tr>`).join("")}</tbody></table></div>`;
};
ACT["run-eval"] = async (el) => {
  el.disabled = true; $("#evalMsg").textContent = "Running…";
  const lim = $("#elim").value; await post("/evaluations", lim ? { limit: Number(lim) } : {}); route();
};

// ----- tools ------------------------------------------------------------------------------------
VIEWS.tools = async () => {
  const [t, m] = await Promise.all([api("/tools"), api("/tools/mcp").catch((e) => ({ error: e.message }))]);
  $("#view").innerHTML = `<h1>Tools &amp; MCP</h1><p class="sub">Every tool has a typed schema, a side-effect class and a pinned digest. The broker denies anything a step did not declare.</p>
    <div class="card"><h2>Registry</h2><table><thead><tr><th>Tool</th><th>Adapter</th><th>Effect</th><th>Schema digest</th><th>Allowed</th><th>Denied</th></tr></thead><tbody>
      ${t.tools.map((x) => `<tr><td class="mono">${esc(x.tool_id)}</td><td>${esc(x.adapter)}</td><td>${esc(x.effect)}</td><td class="mono small">${esc(String(x.schema_digest).slice(0, 16))}</td><td>${x.allowed_calls}</td><td class="${x.denied_calls ? "bad" : ""}">${x.denied_calls}</td></tr>`).join("")}</tbody></table></div>
    <div class="card"><h2>Bundled MCP server</h2>${m.error ? `<p class="bad">${esc(m.error)}</p>` : `
      <div class="kv small"><div>Transport</div><div>${esc(m.server)}</div><div>Probe</div><div class="${m.probe.ok ? "ok" : "bad"}">${m.probe.ok ? "ok" : esc((m.probe.code || "") + " " + (m.probe.message || "failed"))}</div>
      <div>Protocol</div><div class="mono">${esc(m.probe.protocol || "")}</div><div>Round trip</div><div>${esc(m.probe.ms ?? "")} ms</div></div>
      <h3>Pinned schemas</h3><table><tbody>${Object.entries(m.pinned).map(([k, v]) => `<tr><td class="mono">${esc(k)}</td><td class="mono small">${esc(v.slice(0, 24))}</td>
        <td>${m.probe.ok && (m.probe.tools || []).includes(k) ? `<span class="ok">matches</span>` : `<span class="warn">not verified</span>`}</td></tr>`).join("")}</tbody></table>`}</div>`;
};

// ----- admin ------------------------------------------------------------------------------------
VIEWS.admin = async () => {
  if (!has("admin")) { $("#view").innerHTML = `<h1>Admin</h1><div class="card empty">You need the admin role for this page.</div>`; return; }
  const [members, audit] = await Promise.all([api("/admin/members"), api("/admin/audit?limit=60")]);
  $("#view").innerHTML = `<h1>Admin</h1><p class="sub">Members, roles, audit log and retention for workspace <b>${esc(S.me.workspace)}</b>. Removing a role ends that person's sessions at once.</p>
    <div class="grid g2"><div class="card"><h2>Members</h2><table><thead><tr><th>Name</th><th>Kind</th><th>Roles</th></tr></thead><tbody>
      ${members.map((m) => `<tr><td>${esc(m.name)}</td><td class="small muted">${esc(m.kind)}</td><td>${m.roles.map((r) => `<span class="pill">${esc(r)} <button class="small-btn" data-action="rmrole" data-uid="${esc(m.id)}" data-role="${esc(r)}" aria-label="Remove ${esc(r)} from ${esc(m.name)}">×</button></span>`).join(" ")}</td></tr>`).join("")}</tbody></table>
      <h3>Add or grant</h3><div class="row"><input id="an" placeholder="name" data-style="width:140px"><select id="ar" data-style="width:auto"><option>viewer</option><option>reviewer</option><option>operator</option><option>admin</option></select>
        <button data-action="addmember">Add</button></div><pre id="newTok" hidden></pre></div>
    <div class="card"><h2>Retention</h2><p class="small muted">Removes unused input artifacts older than the cutoff and leaves tombstones. Runs as a dry run first.</p>
      <div class="row"><label for="rd" data-style="margin:0">Older than (days)</label><input id="rd" type="number" value="30" min="0" data-style="width:90px"><button data-action="retention" data-dry="1">Dry run</button><button class="danger" data-action="retention" data-dry="0">Apply</button></div><pre id="retOut" hidden></pre></div></div>
    <div class="card"><h2>Audit log</h2><table><thead><tr><th>When</th><th>Actor</th><th>Event</th><th>Detail</th></tr></thead><tbody>
      ${audit.map((a) => `<tr><td class="small">${fmtTime(a.ts)}</td><td class="mono small">${esc(a.actor)}</td><td>${esc(a.kind)}</td><td class="mono small">${esc(JSON.stringify(a.detail)).slice(0, 140)}</td></tr>`).join("")}</tbody></table></div>`;
};
ACT.addmember = async () => {
  const r = await post("/admin/members", { name: $("#an").value, roles: [$("#ar").value] });
  if (r.token) { const p = $("#newTok"); p.hidden = false; p.textContent = `Token for ${$("#an").value} (shown once):\n${r.token}`; } else { toast("Role granted"); route(); }
};
ACT.rmrole = async (el) => { if (!confirm(`Remove ${el.dataset.role}?`)) return; await api(`/admin/members/${el.dataset.uid}/roles/${el.dataset.role}`, { method: "DELETE" }); toast("Role removed"); route(); };
ACT.retention = async (el) => {
  if (el.dataset.dry === "0" && !confirm("Apply retention now? This removes old unused inputs.")) return;
  const r = await post("/admin/retention", { older_than_days: Number($("#rd").value), dry_run: el.dataset.dry === "1" });
  const p = $("#retOut"); p.hidden = false; p.textContent = JSON.stringify(r, null, 2);
};

boot();
