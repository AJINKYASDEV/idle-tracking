"use strict";
/* Office Tracker admin website. Plain JS, hash routing, no build step.
   All server timestamps are UTC ("...Z"); everything shown is local time.
   DOM is built with textContent only — never innerHTML — so names and
   reasons typed on laptops can't inject markup. */

const app = document.getElementById("app");
let timers = [];
let pendingDevices = 0;

// ------------------------------------------------------------------ helpers
function h(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(node.dataset, v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

async function api(path, { method = "GET", body } = {}) {
  const opts = { method, credentials: "same-origin", headers: { "X-Requested-With": "fetch" } };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  if (res.status === 401 && !path.endsWith("/login")) {
    location.hash = "#/login";
    throw new ApiError(401, "Please log in.");
  }
  const data = res.headers.get("content-type")?.includes("application/json") ? await res.json() : null;
  if (!res.ok) {
    let msg = data?.detail ?? res.statusText;
    if (Array.isArray(msg)) msg = msg.map((d) => `${(d.loc || []).slice(1).join(".")}: ${d.msg}`).join("; ");
    throw new ApiError(res.status, msg);
  }
  return data;
}

function toast(text) {
  const t = document.getElementById("toast");
  t.textContent = text;
  t.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { t.hidden = true; }, 3500);
}

function every(ms, fn) {
  // A failed refresh (network blip, server waking up) just waits for the next tick.
  const run = () => Promise.resolve().then(fn).catch((err) => { if (err.status !== 401) console.warn(err); });
  run();
  timers.push(setInterval(run, ms));
}

function clearTimers() {
  timers.forEach(clearInterval);
  timers = [];
}

const pad = (n) => String(n).padStart(2, "0");
function localDate(d = new Date()) { return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; }
function fmtTime(iso) { return iso ? new Date(iso).toLocaleString() : "—"; }
function fmtClock(iso) { return iso ? new Date(iso).toLocaleTimeString() : "—"; }
function fmtDur(sec) {
  sec = Math.max(0, Math.round(sec || 0));
  return `${pad(Math.floor(sec / 3600))}:${pad(Math.floor((sec % 3600) / 60))}:${pad(sec % 60)}`;
}
function ago(iso) {
  if (!iso) return "never";
  const s = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return `${Math.max(s, 0)} s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return fmtTime(iso);
}

const STATUS_LABEL = { active: "Active", idle: "Idle", off_hours: "Off Hours", offline: "Offline", unknown: "Unknown" };
const CAPTURE_LABEL = {
  pending: "Pending", delivered: "Sent to laptop", captured: "Captured", failed: "Failed",
  skipped_private: "Skipped: private window", offline: "Employee offline", expired: "Expired",
};
const badge = (status, labels = STATUS_LABEL) => h("span", { class: `badge ${status}` }, labels[status] || status);

function setPendingBadge(n) {
  pendingDevices = n;
  const b = document.getElementById("pending-badge");
  b.textContent = String(n);
  b.hidden = !n;
}

function page(title, subtitle, ...actions) {
  return h("div", { class: "page-head" },
    h("div", null, h("h1", null, title), subtitle ? h("div", { class: "muted small" }, subtitle) : null),
    h("div", { class: "row" }, ...actions));
}

function emptyRow(cols, text) {
  return h("tr", null, h("td", { colspan: cols, class: "empty" }, text));
}

// ------------------------------------------------------------------ login
function viewLogin() {
  document.getElementById("topbar").hidden = true;
  const err = h("div", { class: "error" });
  const email = h("input", { type: "email", id: "email", autocomplete: "username", required: true });
  const password = h("input", { type: "password", id: "password", autocomplete: "current-password", required: true });
  const submit = h("button", { class: "btn", type: "submit" }, "Log in");
  const form = h("form", {
    class: "card login-card",
    onsubmit: async (e) => {
      e.preventDefault();
      err.textContent = "";
      submit.disabled = true;
      try {
        await api("/api/admin/login", { method: "POST", body: { email: email.value, password: password.value } });
        location.hash = "#/dashboard";
      } catch (ex) {
        err.textContent = ex.status === 429 ? "Too many attempts. Please wait a few minutes." : ex.message;
      } finally {
        submit.disabled = false;
      }
    },
  },
  h("h1", null, "Office Tracker"), h("p", { class: "muted" }, "Admin sign in"),
  h("div", { class: "field" }, h("label", { for: "email" }, "Email"), email),
  h("div", { class: "field" }, h("label", { for: "password" }, "Password"), password),
  err, submit);
  app.replaceChildren(h("div", { class: "login-wrap" }, form));
  email.focus();
}

// ------------------------------------------------------------------ dashboard
function viewDashboard() {
  const stats = h("div", { class: "stats" });
  const banner = h("div");
  const tbody = h("tbody");
  const updated = h("span", { class: "muted small" });
  app.replaceChildren(
    page("Team status", "Refreshes every 4 seconds. Times are your local time.", updated),
    banner, stats,
    h("div", { class: "card table-wrap" }, h("table", null,
      h("thead", null, h("tr", null, ...["Name", "Status", "Reason", "Last seen", "Active today", "Idle today"]
        .map((t, i) => h("th", { class: i >= 4 ? "num" : null }, t)))),
      tbody)),
  );
  const today = () => localDate();

  every(4000, async () => {
    const data = await api("/api/admin/employees");
    setPendingBadge(data.pending_devices);
    banner.replaceChildren(data.pending_devices
      ? h("div", { class: "card banner row" }, `${data.pending_devices} new device(s) waiting for approval.`,
        h("a", { class: "btn small", href: "#/devices" }, "Review"))
      : "");
    const counts = { active: 0, idle: 0, off_hours: 0, offline: 0 };
    data.employees.forEach((e) => { if (e.status in counts) counts[e.status] += 1; });
    stats.replaceChildren(...[["active", "Active"], ["idle", "Idle"], ["off_hours", "Off Hours"], ["offline", "Offline"]]
      .map(([k, label]) => h("div", { class: "stat" }, h("div", { class: "value" }, counts[k]), h("div", { class: "label" }, label))));
    tbody.replaceChildren(...(data.employees.length ? data.employees.map((e) => {
      const isToday = e.current_day === today();
      return h("tr", { class: "clickable", onclick: () => { location.hash = `#/employee/${e.id}`; } },
        h("td", null, h("a", { href: `#/employee/${e.id}` }, e.name)),
        h("td", null, badge(e.status)),
        h("td", { class: "wrap" }, e.reason || "—"),
        h("td", { title: fmtTime(e.last_seen_at) }, ago(e.last_seen_at)),
        h("td", { class: "num" }, fmtDur(isToday ? e.day_active_seconds : 0)),
        h("td", { class: "num" }, fmtDur(isToday ? e.day_idle_seconds : 0)));
    }) : [emptyRow(6, "No employees yet. Approve a device on the Devices page to add one.")]));
    updated.textContent = `Updated ${new Date().toLocaleTimeString()}`;
  });
}

// ------------------------------------------------------------------ employee detail
function viewEmployee(id) {
  const head = h("div");
  const captureBox = h("div");
  const capList = h("tbody");
  const dailyBody = h("tbody");
  const histBody = h("tbody");
  const gallery = h("div", { class: "gallery" });
  const galleryNote = h("p", { class: "muted small" });
  const devicesBody = h("tbody");
  const captureBtn = h("button", { class: "btn", type: "button", onclick: requestCapture }, "Capture Now");

  app.replaceChildren(
    head,
    h("div", { class: "card" },
      h("div", { class: "row" }, h("h2", null, "On-demand screenshot"), captureBtn),
      h("p", { class: "muted small" },
        "The laptop takes one screenshot on its next heartbeat (within ~5 s). It refuses while a private window ",
        "(e.g. WhatsApp) is focused. Requests expire after a minute if the laptop doesn't respond."),
      captureBox,
      h("div", { class: "table-wrap" }, h("table", null,
        h("thead", null, h("tr", null, h("th", null, "Requested"), h("th", null, "State"), h("th", null, "Detail"))), capList))),
    h("div", { class: "card" }, h("h2", null, "Screenshots"), galleryNote, gallery),
    h("div", { class: "grid-2" },
      h("div", { class: "card table-wrap" }, h("h2", null, "Last 14 days"), h("table", null,
        h("thead", null, h("tr", null, h("th", null, "Day"), h("th", { class: "num" }, "Active"), h("th", { class: "num" }, "Idle"))),
        dailyBody)),
      h("div", { class: "card table-wrap" }, h("h2", null, "Devices"), h("table", null,
        h("thead", null, h("tr", null, h("th", null, "Device"), h("th", null, "Status"), h("th", null, "Last seen"))),
        devicesBody))),
    h("div", { class: "card table-wrap" }, h("h2", null, "Status history (latest 200)"), h("table", null,
      h("thead", null, h("tr", null, h("th", null, "When"), h("th", null, "From"), h("th", null, "To"), h("th", null, "Reason"))),
      histBody)),
  );

  async function loadHead() {
    const e = await api(`/api/admin/employees/${id}`);
    const isToday = e.current_day === localDate();
    head.replaceChildren(page(e.name,
      `Last seen ${ago(e.last_seen_at)} · today: active ${fmtDur(isToday ? e.day_active_seconds : 0)}, idle ${fmtDur(isToday ? e.day_idle_seconds : 0)}`,
      badge(e.status), e.reason ? h("span", { class: "muted" }, e.reason) : null,
      h("button", { class: "btn ghost small", type: "button", onclick: () => rename(e.name) }, "Rename"),
      h("a", { class: "btn ghost small", href: "#/dashboard" }, "Back")));
    devicesBody.replaceChildren(...(e.devices.length ? e.devices.map((d) => h("tr", null,
      h("td", null, `${d.reported_name} · ${d.short_uid}`), h("td", null, badge(d.status, { active: "Approved", pending: "Pending", revoked: "Revoked" })),
      h("td", null, ago(d.last_seen_at)))) : [emptyRow(3, "Imported from the old system — no device linked yet.")]));
  }

  async function rename(current) {
    const name = prompt("New name", current);
    if (!name || name.trim() === current) return;
    try {
      await api(`/api/admin/employees/${id}`, { method: "PATCH", body: { name: name.trim() } });
      loadHead();
    } catch (ex) { toast(ex.message); }
  }

  let hasOpenCapture = false;
  async function loadCaptures() {
    const data = await api(`/api/admin/employees/${id}/captures`);
    const latest = data.captures[0];
    hasOpenCapture = !!latest && (latest.status === "pending" || latest.status === "delivered");
    captureBtn.disabled = hasOpenCapture;
    captureBox.replaceChildren(latest ? h("p", null, "Latest request: ", badge(latest.status, CAPTURE_LABEL), " ",
      h("span", { class: "muted small" }, latest.detail)) : "");
    capList.replaceChildren(...(data.captures.length ? data.captures.map((c) => h("tr", null,
      h("td", null, fmtTime(c.requested_at)), h("td", null, badge(c.status, CAPTURE_LABEL)),
      h("td", { class: "wrap muted" }, c.detail || ""))) : [emptyRow(3, "No capture requests yet.")]));
    return latest;
  }

  let lastShotCount = -1;
  async function loadShots() {
    const data = await api(`/api/admin/employees/${id}/screenshots`);
    galleryNote.textContent = `Kept for ${data.retention_days} days, then deleted automatically.`;
    if (data.screenshots.length === lastShotCount) return;
    lastShotCount = data.screenshots.length;
    gallery.replaceChildren(...(data.screenshots.length ? data.screenshots.map((s) => h("button", {
      class: "shot", type: "button", onclick: () => openImage(s),
    },
    s.thumb_url ? h("img", { src: s.thumb_url, alt: `Screenshot ${fmtTime(s.taken_at)}`, loading: "lazy" })
      : h("div", { class: "empty" }, "Image storage not configured"),
    h("div", { class: "meta" }, fmtTime(s.taken_at), s.reason ? h("div", { class: "muted" }, s.reason) : null)))
      : [h("p", { class: "empty" }, "No screenshots.")]));
  }

  async function requestCapture() {
    captureBtn.disabled = true;
    try {
      const req = await api(`/api/admin/employees/${id}/capture`, { method: "POST" });
      toast(req.status === "offline" ? "Employee is offline — nothing was requested." : "Capture requested.");
    } catch (ex) {
      toast(ex.message);
    }
    loadCaptures();
  }

  async function loadStatic() {
    const end = localDate();
    const startD = new Date(); startD.setDate(startD.getDate() - 13);
    const [daily, hist] = await Promise.all([
      api(`/api/admin/employees/${id}/daily?start=${localDate(startD)}&end=${end}`),
      api(`/api/admin/employees/${id}/history?limit=200`),
    ]);
    dailyBody.replaceChildren(...(daily.days.length ? daily.days.slice().reverse().map((d) => h("tr", null,
      h("td", null, d.day), h("td", { class: "num" }, fmtDur(d.active_seconds)), h("td", { class: "num" }, fmtDur(d.idle_seconds))))
      : [emptyRow(3, "No data in the last 14 days.")]));
    histBody.replaceChildren(...(hist.history.length ? hist.history.map((r) => h("tr", null,
      h("td", null, fmtTime(r.occurred_at)), h("td", null, STATUS_LABEL[r.from_status] || r.from_status || "—"),
      h("td", null, badge(r.to_status)), h("td", { class: "wrap" }, r.reason || "")))
      : [emptyRow(4, "No status changes recorded.")]));
  }

  // Poll fast while a capture is in flight so the new image shows up promptly.
  every(5000, () => { loadHead().catch(() => {}); loadStatic().catch(() => {}); });
  let tick = 0;
  every(2000, async () => {
    tick += 1;
    const latest = await loadCaptures().catch(() => null);
    if (tick === 1 || hasOpenCapture || tick % 5 === 0 || latest?.status === "captured") await loadShots().catch(() => {});
  });
}

function openImage(shot) {
  const close = () => modal.remove();
  const modal = h("div", { class: "modal", role: "dialog", "aria-label": "Screenshot", onclick: (e) => { if (e.target === modal) close(); } },
    shot.full_url ? h("img", { src: shot.full_url, alt: `Screenshot ${fmtTime(shot.taken_at)}` }) : h("p", null, "Image unavailable"),
    h("div", { class: "row" },
      h("span", { class: "muted" }, fmtTime(shot.taken_at)),
      h("a", { class: "btn small", href: shot.download_path }, "Download"),
      h("button", { class: "btn ghost small", type: "button", onclick: close }, "Close")));
  document.addEventListener("keydown", function esc(e) {
    if (e.key === "Escape") { close(); document.removeEventListener("keydown", esc); }
  });
  document.body.append(modal);
}

// ------------------------------------------------------------------ reports
async function viewReports() {
  const { employees } = await api("/api/admin/employees");
  const empSel = h("select", { id: "emp" }, h("option", { value: "" }, "All employees"),
    ...employees.map((e) => h("option", { value: e.id }, e.name)));
  const start = h("input", { type: "date", id: "start" });
  const end = h("input", { type: "date", id: "end" });
  const tbody = h("tbody");
  const links = h("div", { class: "row" });
  const label = h("div", { class: "muted small" });

  function setRange(kind) {
    const now = new Date();
    let s = null;
    if (kind === "daily") s = new Date(now);
    if (kind === "weekly") { s = new Date(now); s.setDate(now.getDate() - ((now.getDay() + 6) % 7)); }
    if (kind === "monthly") s = new Date(now.getFullYear(), now.getMonth(), 1);
    start.value = s ? localDate(s) : "";
    end.value = s ? localDate(now) : "";
    run();
  }

  function query(extra) {
    const p = new URLSearchParams();
    if (start.value) p.set("start", start.value);
    if (end.value) p.set("end", end.value);
    if (empSel.value) p.set("employee_id", empSel.value);
    Object.entries(extra || {}).forEach(([k, v]) => p.set(k, v));
    return p.toString();
  }

  async function run() {
    label.textContent = start.value || end.value ? `${start.value || "beginning"} → ${end.value || "today"}` : "Full history";
    const data = await api(`/api/admin/reports/summary?${query()}`);
    tbody.replaceChildren(...(data.rows.length ? data.rows.map((r) => h("tr", null,
      h("td", null, r.name), h("td", { class: "num" }, r.days),
      h("td", { class: "num" }, fmtDur(r.active_seconds)), h("td", { class: "num" }, fmtDur(r.idle_seconds))))
      : [emptyRow(4, "No data for this range.")]));
    links.replaceChildren(
      h("a", { class: "btn small", href: `/api/admin/reports/summary?${query({ format: "csv" })}` }, "Download totals CSV"),
      h("a", { class: "btn ghost small", href: `/api/admin/reports/daily?${query({ format: "csv" })}` }, "Download per-day CSV"),
      ...(empSel.value ? [h("a", {
        class: "btn ghost small",
        href: `/api/admin/reports/history?${query({ tz_offset_minutes: new Date().getTimezoneOffset() })}`,
      }, "Download status changes CSV")] : []));
  }

  app.replaceChildren(
    page("Reports", "Days are each laptop's local calendar day."),
    h("div", { class: "card" },
      h("div", { class: "row" }, ...[["daily", "Today"], ["weekly", "This week"], ["monthly", "This month"], ["full", "Full history"]]
        .map(([k, t]) => h("button", { class: "btn ghost small", type: "button", onclick: () => setRange(k) }, t))),
      h("div", { class: "inline-fields", style: null },
        h("div", { class: "field" }, h("label", { for: "emp" }, "Employee"), empSel),
        h("div", { class: "field" }, h("label", { for: "start" }, "From"), start),
        h("div", { class: "field" }, h("label", { for: "end" }, "To"), end)),
      h("button", { class: "btn", type: "button", onclick: run }, "Show")),
    h("div", { class: "card" }, h("div", { class: "page-head" }, label, links),
      h("div", { class: "table-wrap" }, h("table", null,
        h("thead", null, h("tr", null, h("th", null, "Employee"), h("th", { class: "num" }, "Days"),
          h("th", { class: "num" }, "Active"), h("th", { class: "num" }, "Idle"))), tbody))),
  );
  empSel.addEventListener("change", run);
  setRange("daily");
}

// ------------------------------------------------------------------ devices
async function viewDevices() {
  const body = h("tbody");
  app.replaceChildren(
    page("Devices", "Each laptop registers itself on first run. Approve it to start receiving its data; revoke to cut it off."),
    h("div", { class: "card table-wrap" }, h("table", null,
      h("thead", null, h("tr", null, ...["Name typed on laptop", "Device", "Status", "Employee", "Registered", "Last seen", ""]
        .map((t) => h("th", null, t)))), body)));

  async function load() {
    const [{ devices }, { employees, pending_devices: pending }] = await Promise.all([
      api("/api/admin/devices"), api("/api/admin/employees")]);
    setPendingBadge(pending);
    body.replaceChildren(...(devices.length ? devices.map((d) => {
      const actions = h("div", { class: "row" });
      if (d.status === "pending" || d.status === "revoked") {
        const sel = h("select", { "aria-label": "Link to employee" },
          h("option", { value: "" }, `New employee "${d.reported_name}"`),
          ...employees.map((e) => h("option", { value: e.id, selected: e.id === d.employee_id }, `Link to ${e.name} (#${e.id})`)));
        actions.append(sel, h("button", {
          class: "btn small", type: "button",
          onclick: () => act(`/api/admin/devices/${d.id}/approve`, "POST", { employee_id: sel.value ? Number(sel.value) : null }),
        }, d.status === "revoked" ? "Re-approve" : "Approve"));
      }
      if (d.status === "pending") {
        actions.append(h("button", {
          class: "btn danger small", type: "button",
          onclick: () => confirm(`Delete the registration from "${d.reported_name}"?`) && act(`/api/admin/devices/${d.id}`, "DELETE"),
        }, "Reject"));
      }
      if (d.status === "active") {
        actions.append(h("button", {
          class: "btn danger small", type: "button",
          onclick: () => confirm(`Revoke ${d.reported_name}'s device? It will stop being able to send data.`) && act(`/api/admin/devices/${d.id}/revoke`, "POST"),
        }, "Revoke"));
      }
      return h("tr", null, h("td", null, d.reported_name), h("td", { class: "muted" }, d.short_uid),
        h("td", null, badge(d.status, { active: "Approved", pending: "Pending", revoked: "Revoked" })),
        h("td", null, d.employee_name ? h("a", { href: `#/employee/${d.employee_id}` }, d.employee_name) : "—"),
        h("td", null, fmtTime(d.created_at)), h("td", null, ago(d.last_seen_at)), h("td", null, actions));
    }) : [emptyRow(7, "No devices have registered yet. Install the client on a laptop to see it here.")]));
  }

  async function act(path, method, bodyJson) {
    try {
      await api(path, { method, body: bodyJson });
      await load();
    } catch (ex) { toast(ex.message); }
  }
  await load();
}

// ------------------------------------------------------------------ settings
async function viewSettings() {
  const s = await api("/api/admin/settings");
  const err = h("div", { class: "error" });
  const idle = h("input", { type: "number", id: "idle", min: 1, max: 120, value: Math.round(s.idle_threshold_seconds / 60), required: true });
  const ws = h("input", { type: "time", id: "ws", value: s.work_start, required: true });
  const we = h("input", { type: "time", id: "we", value: s.work_end, required: true });
  const kw = (id, list) => h("textarea", { id }, list.join(", "));
  const dist = kw("dist", s.distraction_keywords);
  const work = kw("work", s.working_keywords);
  const priv = kw("priv", s.privacy_excluded_keywords);
  const split = (t) => t.value.split(/[,\n]/).map((x) => x.trim()).filter(Boolean);

  const form = h("form", {
    class: "card",
    onsubmit: async (e) => {
      e.preventDefault();
      err.textContent = "";
      try {
        await api("/api/admin/settings", {
          method: "PUT",
          body: {
            idle_threshold_seconds: Number(idle.value) * 60, work_start: ws.value, work_end: we.value,
            distraction_keywords: split(dist), working_keywords: split(work), privacy_excluded_keywords: split(priv),
          },
        });
        toast("Saved. Laptops pick this up on their next heartbeat (≈5 s).");
      } catch (ex) { err.textContent = ex.message; }
    },
  },
  h("div", { class: "inline-fields" },
    h("div", { class: "field" }, h("label", { for: "idle" }, "Idle after (minutes)"), idle),
    h("div", { class: "field" }, h("label", { for: "ws" }, "Work starts"), ws),
    h("div", { class: "field" }, h("label", { for: "we" }, "Work ends"), we)),
  h("div", { class: "field" }, h("label", { for: "dist" }, "Distraction keywords"),
    h("span", { class: "muted small" }, "A focused window whose title contains one of these counts as Idle (Distraction)."), dist),
  h("div", { class: "field" }, h("label", { for: "work" }, "Working keywords"),
    h("span", { class: "muted small" }, "Shown as the reason while Active."), work),
  h("div", { class: "field" }, h("label", { for: "priv" }, "Never track (privacy)"),
    h("span", { class: "muted small" }, "Windows matching these are never inspected, and no screenshot is taken while one is focused."), priv),
  err, h("button", { class: "btn", type: "submit" }, "Save settings"),
  h("p", { class: "muted small" }, `Last changed ${fmtTime(s.updated_at)}.`));

  const retentionBtn = h("button", {
    class: "btn ghost small", type: "button",
    onclick: async () => {
      retentionBtn.disabled = true;
      try {
        const r = await api("/api/admin/maintenance/retention", { method: "POST" });
        toast(`Removed ${r.removed} screenshot(s) older than ${r.retention_days} days.`);
      } catch (ex) { toast(ex.message); } finally { retentionBtn.disabled = false; }
    },
  }, "Run cleanup now");

  app.replaceChildren(page("Settings", "Applies to every laptop."), form,
    h("div", { class: "card" }, h("h2", null, "Screenshot retention"),
      h("p", { class: "muted" }, `Screenshots older than ${s.retention_days} days are deleted from Cloudinary and the database automatically `,
        "(set with SCREENSHOT_RETENTION_DAYS on the server)."), retentionBtn));
}

// ------------------------------------------------------------------ account
async function viewAccount() {
  const me = await api("/api/admin/me");
  const err = h("div", { class: "error" });
  const cur = h("input", { type: "password", id: "cur", autocomplete: "current-password", required: true });
  const nw = h("input", { type: "password", id: "nw", autocomplete: "new-password", minlength: 10, required: true });
  const nw2 = h("input", { type: "password", id: "nw2", autocomplete: "new-password", minlength: 10, required: true });
  const form = h("form", {
    class: "card",
    onsubmit: async (e) => {
      e.preventDefault();
      err.textContent = "";
      if (nw.value !== nw2.value) { err.textContent = "New passwords do not match."; return; }
      try {
        await api("/api/admin/change-password", { method: "POST", body: { current_password: cur.value, new_password: nw.value } });
        form.reset();
        toast("Password changed. Other sessions were signed out.");
      } catch (ex) { err.textContent = ex.message; }
    },
  },
  h("h2", null, "Change password"),
  h("div", { class: "field" }, h("label", { for: "cur" }, "Current password"), cur),
  h("div", { class: "field" }, h("label", { for: "nw" }, "New password (at least 10 characters)"), nw),
  h("div", { class: "field" }, h("label", { for: "nw2" }, "Repeat new password"), nw2),
  err, h("button", { class: "btn", type: "submit" }, "Change password"));
  app.replaceChildren(page("Account", `Signed in as ${me.email}`), form);
}

// ------------------------------------------------------------------ router
const routes = {
  login: viewLogin, dashboard: viewDashboard, employee: viewEmployee, reports: viewReports,
  devices: viewDevices, settings: viewSettings, account: viewAccount,
};

async function route() {
  clearTimers();
  document.querySelectorAll(".modal").forEach((m) => m.remove());
  const [name, arg] = location.hash.replace(/^#\/?/, "").split("/");
  const view = routes[name] || viewDashboard;
  if (view !== viewLogin) {
    document.getElementById("topbar").hidden = false;
    document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.route === (name || "dashboard")));
  }
  try {
    await view(arg);
  } catch (ex) {
    if (ex.status !== 401) app.replaceChildren(h("div", { class: "card error" }, `Could not load this page: ${ex.message}`));
  }
}

document.getElementById("logout-btn").addEventListener("click", async () => {
  try { await api("/api/admin/logout", { method: "POST" }); } catch (_) { /* already logged out */ }
  location.hash = "#/login";
});
window.addEventListener("hashchange", route);
route();
