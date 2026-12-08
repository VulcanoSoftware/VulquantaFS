"""The ``/outage`` toggle page.

Served without authentication as an inert shell (no configuration, no
secrets): the page logs in through ``POST /login``, keeps the bearer
token in ``sessionStorage`` and does every registry call with it, so
the same root-app authentication and admin checks apply as everywhere
else.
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
    font: 15px/1.5 system-ui, sans-serif;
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
  .primary { background: #3b5bdb; border-color: #3b5bdb; }
  .primary:hover { background: #4c6ef5; }
  .error { color: #ff8787; min-height: 18px; font-size: 13px; margin-top: 10px; }
  .row {
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; padding: 10px 0; border-top: 1px solid #2c313f;
  }
  .row:first-of-type { border-top: none; }
  .platform { font-weight: 600; text-transform: capitalize; }
  .state { color: #9aa1b2; font-size: 12px; }
  .toggle {
    min-width: 96px; border-radius: 999px;
  }
  .toggle.on { background: #2f9e44; border-color: #2f9e44; color: #fff; }
  .controls { display: flex; gap: 8px; margin-bottom: 16px; }
  .controls label { margin: 0; align-self: center; }
  .controls input, .controls select { width: auto; }
  #panel { display: none; }
  .head { display: flex; justify-content: space-between; align-items: center; }
  .head button { font-size: 12px; }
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
    <p style="margin-top:16px"><button class="primary" id="do-login">Log in</button></p>
    <div class="error" id="login-error"></div>
  </div>
  <div id="panel">
    <div class="head">
      <h1 style="margin:0 0 12px">Outage simulation</h1>
      <button id="do-logout">Log out</button>
    </div>
    <div class="controls">
      <label for="mode">Mode</label>
      <select id="mode">
        <option value="silent">silent</option>
        <option value="down">down</option>
        <option value="slow">slow</option>
      </select>
      <label for="delay">Delay (s, slow)</label>
      <input id="delay" type="number" min="0" step="0.5" value="5" style="width:80px">
    </div>
    <div id="rows"></div>
    <div class="error" id="panel-error"></div>
  </div>
</div>
<script>
const PLATFORMS = ["telegram", "discord", "github", "gitlab"];
const $ = (id) => document.getElementById(id);
const tokenKey = "outage-token";

async function api(method, path, body) {
  const headers = {};
  const token = sessionStorage.getItem(tokenKey);
  if (token) headers["Authorization"] = "Bearer " + token;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const resp = await fetch(path, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!resp.ok) {
    const ex = new Error((await resp.text()) || (resp.status + " " + resp.statusText));
    ex.status = resp.status;
    throw ex;
  }
  return resp.json().catch(() => ({}));
}

function render(status) {
  const rows = $("rows");
  rows.innerHTML = "";
  for (const platform of PLATFORMS) {
    const active = status[platform];
    const row = document.createElement("div");
    row.className = "row";
    const left = document.createElement("div");
    left.innerHTML = '<div class="platform">' + platform + '</div><div class="state">' +
      (active ? active.mode + " &middot; waiting " + active.waiting : "healthy") + '</div>';
    const btn = document.createElement("button");
    btn.className = "toggle" + (active ? " on" : "");
    btn.textContent = active ? "ON" : "OFF";
    btn.onclick = async () => {
      try {
        if (active) {
          await api("DELETE", "/api/outage/" + platform);
        } else {
          const mode = $("mode").value;
          const delay = mode === "slow" ? Number($("delay").value) || 0 : 0;
          await api("POST", "/api/outage/" + platform, { mode, delay_s: delay });
        }
        refresh();
      } catch (ex) { $("panel-error").textContent = ex.message; }
    };
    row.append(left, btn);
    rows.append(row);
  }
}

async function refresh() {
  try { render(await api("GET", "/api/outage")); }
  catch (ex) {
    $("panel-error").textContent = ex.message;
    if (ex.status === 401) { logout(); }
  }
}

function logout() {
  sessionStorage.removeItem(tokenKey);
  $("panel").style.display = "none";
  $("login").style.display = "block";
}

$("do-login").onclick = async () => {
  $("login-error").textContent = "";
  try {
    const resp = await fetch("/login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: $("username").value, password: $("password").value }),
    });
    if (!resp.ok) throw new Error("Login failed");
    sessionStorage.setItem(tokenKey, (await resp.json()).token);
    $("login").style.display = "none";
    $("panel").style.display = "block";
    await refresh();
  } catch (ex) { $("login-error").textContent = ex.message; }
};
$("do-logout").onclick = logout;
$("password").addEventListener("keydown", (e) => { if (e.key === "Enter") $("do-login").click(); });

if (sessionStorage.getItem(tokenKey)) {
  $("login").style.display = "none";
  $("panel").style.display = "block";
  refresh();
}
setInterval(() => {
  if ($("panel").style.display === "block") refresh();
}, 3000);
</script>
</body>
</html>
"""
