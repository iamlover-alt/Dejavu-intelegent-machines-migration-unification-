const $ = (id) => document.getElementById(id);
const STORAGE_KEY = "midplane_app_token";
const SESSION_LOST =
  "Sign-in did not stick in this browser. The sign-in cookie was blocked or the session expired. Please sign in again.";

let memoryToken = null;

function storedToken() {
  if (memoryToken) return memoryToken;
  try {
    return sessionStorage.getItem(STORAGE_KEY);
  } catch (err) {
    return null;
  }
}

function rememberToken(token) {
  memoryToken = token;
  try {
    sessionStorage.setItem(STORAGE_KEY, token);
  } catch (err) {
    // Private mode may refuse sessionStorage; in-memory still works for this page load.
  }
}

function forgetToken() {
  memoryToken = null;
  try {
    sessionStorage.removeItem(STORAGE_KEY);
  } catch (err) {
    /* ignore */
  }
}

async function api(path, options = {}) {
  const opts = { credentials: "same-origin", ...options };
  const headers = { Accept: "application/json", ...(opts.headers || {}) };
  const token = storedToken();
  if (token && !opts.skipBearer && !headers.Authorization) {
    headers.Authorization = "Bearer " + token;
  }
  opts.headers = headers;
  const res = await fetch(path, opts);
  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch (err) {
    data = { raw: text };
  }
  if (res.status === 401 && !opts.skipAuthRedirect) {
    forgetToken();
    try {
      await fetch("/app/session", { method: "DELETE", credentials: "same-origin" });
    } catch (err) {
      /* ignore */
    }
    setSignedIn(false);
    showError("signin-error", SESSION_LOST);
  }
  return { ok: res.ok, status: res.status, data };
}

function showError(id, message) {
  const el = $(id);
  el.textContent = message;
  el.classList.toggle("hidden", !message);
}

function setSignedIn(on) {
  $("signin").classList.toggle("hidden", on);
  $("app").classList.toggle("hidden", !on);
  $("signout").classList.toggle("hidden", !on);
  if (on) showError("signin-error", "");
}

async function cookieSessionWorks() {
  const res = await api("/app/session", { skipAuthRedirect: true, skipBearer: true });
  return res.ok && res.data && res.data.authenticated;
}

async function refreshHealth() {
  const box = $("health");
  const res = await api("/v1/health", { skipAuthRedirect: true });
  const ok = res.ok && res.data && res.data.status === "ok";
  box.innerHTML = `<span class="dot ${ok ? "ok" : "bad"}"></span><span>${ok ? "Gateway is up" : "Gateway health check failed"}</span>`;
}

async function refreshAgents() {
  const res = await api("/v1/agents?limit=100");
  const list = $("agents");
  if (res.status === 401) return;
  if (!res.ok) {
    list.innerHTML = `<li class="error">Could not load agents (${res.status})</li>`;
    return;
  }
  const rows = (res.data && res.data.data) || [];
  if (!rows.length) {
    list.innerHTML = `<li class="meta">No agents in the roster.</li>`;
    return;
  }
  list.innerHTML = rows.map((a) => {
    const title = a.title || a.name || a.id;
    const meta = [a.kind, a.status].filter(Boolean).join(" · ");
    return `<li><strong>${escapeHtml(title)}</strong><div class="meta">${escapeHtml(meta || a.id)}</div></li>`;
  }).join("");
}

async function refreshEpisodes() {
  const res = await api("/v1/episodes?limit=20");
  const list = $("episodes");
  if (res.status === 401) return;
  if (!res.ok) {
    list.innerHTML = `<li class="error">Could not load episodes (${res.status})</li>`;
    return;
  }
  const rows = (res.data && res.data.data) || [];
  if (!rows.length) {
    list.innerHTML = `<li class="meta">No episodes yet. Start a run below.</li>`;
    return;
  }
  list.innerHTML = rows.map((e) => {
    const score = e.quality_score != null ? `score ${e.quality_score}` : "";
    const meta = [e.source, e.outcome, score, e.created_at].filter(Boolean).join(" · ");
    return `<li><strong>${escapeHtml(e.episode_id)}</strong><div class="meta">${escapeHtml(meta)}</div></li>`;
  }).join("");
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

$("task").addEventListener("change", () => {
  const schema = $("task").value === "schema_agent";
  $("input-label").textContent = schema ? "Goal" : "Diff";
  $("input").placeholder = schema ? "Describe the schema or connector goal…" : "Paste a small diff…";
});

$("signin-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  showError("signin-error", "");
  const token = $("token").value.trim();
  const res = await api("/app/session", {
    method: "POST",
    skipAuthRedirect: true,
    skipBearer: true,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token }),
  });
  if (!res.ok) {
    showError("signin-error", "That token was not accepted.");
    return;
  }
  $("token").value = "";
  // Prefer the HttpOnly cookie. Only keep the token in this tab if the cookie
  // is not sent back (common in some iOS in-app webviews).
  if (await cookieSessionWorks()) {
    forgetToken();
  } else {
    rememberToken(token);
  }
  setSignedIn(true);
  await loadWorkspace();
});

$("signout").addEventListener("click", async () => {
  forgetToken();
  await api("/app/session", { method: "DELETE", skipAuthRedirect: true, skipBearer: true });
  setSignedIn(false);
});

$("run-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  showError("run-error", "");
  $("run-result").textContent = "Starting…";
  const task = $("task").value;
  const value = $("input").value;
  const input = task === "schema_agent" ? { goal: value } : { diff: value };
  const created = await api("/v1/runs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ task_type: task, input }),
  });
  if (created.status === 401) return;
  if (!created.ok) {
    const message = created.data && created.data.error && created.data.error.message;
    showError("run-error", message || `Could not start the run (${created.status}).`);
    $("run-result").textContent = "";
    return;
  }
  const runId = created.data.run_id;
  $("run-result").textContent = `Run ${runId} is ${created.data.status}. Waiting…`;
  let status = created.data.status;
  for (let i = 0; i < 40 && (status === "queued" || status === "running"); i++) {
    await new Promise((r) => setTimeout(r, 400));
    const check = await api(`/v1/runs/${encodeURIComponent(runId)}`);
    if (check.status === 401) return;
    if (!check.ok) break;
    status = check.data.status;
    $("run-result").textContent = `Run ${runId} is ${status}.`;
    if (check.data.episode_id) {
      $("run-result").textContent = `Run ${runId} is ${status}. Episode ${check.data.episode_id}.`;
    }
  }
  await refreshEpisodes();
});

async function loadWorkspace() {
  // Health is a public route and can succeed with no session. Authenticated
  // calls must run through api() so a 401 returns to the sign-in form.
  await Promise.all([refreshHealth(), refreshAgents(), refreshEpisodes()]);
}

(async () => {
  if (await cookieSessionWorks()) {
    forgetToken();
    setSignedIn(true);
    await loadWorkspace();
    return;
  }
  if (storedToken()) {
    const session = await api("/app/session", { skipAuthRedirect: true });
    if (session.ok && session.data && session.data.authenticated) {
      setSignedIn(true);
      await loadWorkspace();
      return;
    }
    forgetToken();
  }
  setSignedIn(false);
})();
