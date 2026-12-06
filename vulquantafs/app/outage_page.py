"""The ``/outage`` administration page.

Served without authentication as an inert shell -- it holds no
configuration and no secrets. The page logs in through ``POST /login``,
keeps the bearer token in ``sessionStorage`` and calls the admin-only
``/api/outage`` endpoints with it, so the normal authentication and the
admin check apply to every action it takes.
"""

OUTAGE_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VulquantaFS outage simulation</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: flex; align-items: center;
    justify-content: center; background: #12141a; color: #e6e8ee;
    font: 15px/1.5 system-ui, sans-serif; padding: 16px;
  }
  .card {
    background: #1b1e27; border: 1px solid #2c313f; border-radius: 12px;
    padding: 28px; width: 100%; max-width: 560px;
  }
  h1 { font-size: 18px; margin: 0 0 18px; }
  label { display: block; margin: 12px 0 4px; color: #9aa1b2; font-size: 13px; }
  input, select {
    width: 100%; padding: 8px 10px; border-radius: 8px; border: 1px solid #2c313f;
    background: #12141a; color: #e6e8ee; font: inherit;
  }
  button {
    padding: 8px 14px; border-radius: 8px; border: 1px solid #2c313f;
    background: #262b38; color: #e6e8ee; font: inherit; cursor: pointer;
  }
  button:hover { background: #323950; }
  button:disabled { opacity: 0.5; cursor: default; }
  .primary { background: #3b5bdb; border-color: #3b5bdb; }
  .primary:hover { background: #4c6ef5; }
  .error { color: #ff8787; min-height: 18px; font-size: 13px; margin-top: 10px; }
  .hint { color: #9aa1b2; font-size: 12px; margin: 4px 0 18px; }
  .row {
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; padding: 10px 0; border-top: 1px solid #2c313f;
  }
  .platform { font-weight: 600; text-transform: capitalize; }
  .state { color: #9aa1b2; font-size: 12px; }
  .toggle { min-width: 96px; border-radius: 999px; }
  .toggle.on { background: #2f9e44; border-color: #2f9e44; color: #fff; }
  .controls { display: flex; flex-wrap: wrap; gap: 10px; align-items: end; }
  .controls div { flex: 1 1 140px; }
  .controls label { margin-top: 0; }
  .head { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  .head h1 { margin: 0 0 12px; }
  #panel, #login { display: none; }
  #panel.visible, #login.visible { display: block; }
</style>
</head>
<body>
<div class="card">
  <div id="login">
    <h1>VulquantaFS &mdash; admin login</h1>
    <label for="username">Username</label>
    <input id="username" autocomplete="username">
    <label for="password">Password</label>
    <input id="password" type="password" autocomplete="current-password">
    <p><button class="primary" id="do-login">Log in</button></p>
    <div class="error" id="login-error"></div>
  </div>

  <div id="panel">
    <div class="head">
      <h1>Outage simulation</h1>
      <button id="do-logout">Log out</button>
    </div>
    <p class="hint">
      Every backend call to the selected platform is affected: <b>down</b>
      refuses it, <b>silent</b> holds it until the outage is lifted, and
      <b>slow</b> delays it. This is a test tool.
    </p>
    <div class="controls">
      <div>
        <label for="mode">Mode</label>
        <select id="mode">
          <option value="silent">silent</option>
          <option value="down">down</option>
          <option value="slow">slow</option>
        </select>
      </div>
      <div>
        <label for="delay">Delay in seconds (slow)</label>
        <input id="delay" type="number" min="0" step="0.5" value="5">
      </div>
    </div>
    <div id="rows"></div>
    <div class="error" id="panel-error"></div>
  </div>
</div>
<script>
const PLATFORMS = ["telegram", "discord", "github", "gitlab"];
const TOKEN_KEY = "vulquantafs-outage-token";
const $ = (id) => document.getElementById(id);

function show(which) {
  $("login").classList.toggle("visible", which === "login");
  $("panel").classList.toggle("visible", which === "panel");
}

async function api(method, path, body) {
  const headers = {};
  const token = sessionStorage.getItem(TOKEN_KEY);
  if (token) headers["Authorization"] = "Bearer " + token;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch("/api" + path, {
    method: method,
    headers: headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const text = await response.text();
    const error = new Error(text || response.status + " " + response.statusText);
    error.status = response.status;
    throw error;
  }
  return response.json().catch(() => ({}));
}

function render(status) {
  const rows = $("rows");
  rows.replaceChildren();
  for (const platform of PLATFORMS) {
    const active = status[platform];
    const row = document.createElement("div");
    row.className = "row";

    const left = document.createElement("div");
    const name = document.createElement("div");
    name.className = "platform";
    name.textContent = platform;
    const state = document.createElement("div");
    state.className = "state";
    state.textContent = active
      ? active.mode + " since " + new Date(active.since * 1000).toLocaleTimeString() +
        ", " + active.waiting + " call(s) waiting"
      : "healthy";
    left.append(name, state);

    const button = document.createElement("button");
    button.className = "toggle" + (active ? " on" : "");
    button.textContent = active ? "ON" : "OFF";
    button.onclick = async () => {
      button.disabled = true;
      $("panel-error").textContent = "";
      try {
        if (active) {
          await api("DELETE", "/outage/" + platform);
        } else {
          const mode = $("mode").value;
          const delay = mode === "slow" ? Number($("delay").value) || 0 : 0;
          await api("POST", "/outage/" + platform, { mode: mode, delay_s: delay });
        }
        await refresh();
      } catch (error) {
        $("panel-error").textContent = error.message;
      } finally {
        button.disabled = false;
      }
    };

    row.append(left, button);
    rows.append(row);
  }
}

async function refresh() {
  try {
    render(await api("GET", "/outage"));
  } catch (error) {
    $("panel-error").textContent = error.message;
    if (error.status === 401 || error.status === 403) logout();
  }
}

function logout() {
  sessionStorage.removeItem(TOKEN_KEY);
  show("login");
}

$("do-login").onclick = async () => {
  $("login-error").textContent = "";
  try {
    const response = await fetch("/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: $("username").value,
        password: $("password").value,
      }),
    });
    if (!response.ok) throw new Error("Login failed: " + (await response.text()));
    sessionStorage.setItem(TOKEN_KEY, (await response.json()).token);
    show("panel");
    await refresh();
  } catch (error) {
    $("login-error").textContent = error.message;
  }
};
$("do-logout").onclick = logout;
$("password").addEventListener("keydown", (event) => {
  if (event.key === "Enter") $("do-login").click();
});

if (sessionStorage.getItem(TOKEN_KEY)) {
  show("panel");
  refresh();
} else {
  show("login");
}
setInterval(() => {
  if ($("panel").classList.contains("visible")) refresh();
}, 3000);
</script>
</body>
</html>
"""
