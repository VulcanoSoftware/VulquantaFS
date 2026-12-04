"""The ``/outage`` page: switches for the simulated platform outages.

The page itself is a static shell without any data. It logs in through
``/login`` and does everything else through ``/api/outage``, so the usual
authentication and the admin check apply. All urls are relative, which keeps it
working behind a reverse proxy that serves VulquantaFS under a sub path.
"""

OUTAGE_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VulquantaFS outage simulation</title>
<style>
  :root { color-scheme: light dark; }
  body { max-width: 32rem; margin: 2rem auto; padding: 0 1rem;
         font: 15px/1.5 system-ui, sans-serif; }
  label { display: block; margin: .5rem 0; }
  input, select, button { font: inherit; padding: .35rem .6rem; }
  .row { display: flex; justify-content: space-between; align-items: center;
         gap: 1rem; padding: .6rem 0; border-top: 1px solid #8884; }
  .on { background: #c92a2a; color: #fff; border: 0; border-radius: 4px; }
  .error { color: #e03131; min-height: 1.5rem; }
  [hidden] { display: none; }
</style>
</head>
<body>
<h1>Outage simulation</h1>
<form id="login">
  <label>Username <input id="username" autocomplete="username"></label>
  <label>Password
    <input id="password" type="password" autocomplete="current-password"></label>
  <button type="submit">Log in as admin</button>
</form>
<main id="panel" hidden>
  <label>Mode
    <select id="mode">
      <option value="silent">silent (calls get no answer)</option>
      <option value="down">down (calls are refused)</option>
      <option value="slow">slow (calls are delayed)</option>
    </select></label>
  <label>Delay in seconds (slow only)
    <input id="delay" type="number" min="0" max="600" step="0.5" value="5"></label>
  <div id="rows"></div>
  <button id="logout" type="button">Log out</button>
</main>
<p class="error" id="error" role="alert"></p>
<script>
const PLATFORMS = ["telegram", "discord", "github", "gitlab"];
const $ = (id) => document.getElementById(id);
const KEY = "vulquantafs-outage-token";

function show(loggedIn) {
  $("panel").hidden = !loggedIn;
  $("login").hidden = loggedIn;
}

function logout(message) {
  sessionStorage.removeItem(KEY);
  show(false);
  $("error").textContent = message || "";
}

async function api(method, path, body) {
  const headers = { Authorization: "Bearer " + sessionStorage.getItem(KEY) };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 401) {
    logout("Please log in again.");
    throw new Error("Please log in again.");
  }
  if (response.status === 403) {
    logout("This user is not an admin (or is read-only).");
    throw new Error("This user is not an admin (or is read-only).");
  }
  if (!response.ok) throw new Error(await response.text());
  return response.json();
}

function render(status) {
  $("rows").replaceChildren(...PLATFORMS.map((platform) => {
    const active = status[platform];
    const row = document.createElement("div");
    row.className = "row";
    const text = document.createElement("span");
    text.textContent = platform + ": " + (active
      ? active.mode + ", " + active.waiting + " call(s) waiting" : "healthy");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = active ? "Lift outage" : "Start outage";
    if (active) button.className = "on";
    button.onclick = async () => {
      try {
        if (active) {
          await api("DELETE", "api/outage/" + platform);
        } else {
          const mode = $("mode").value;
          const delay_s = mode === "slow" ? Number($("delay").value) || 0 : 0;
          await api("POST", "api/outage/" + platform, { mode, delay_s });
        }
        $("error").textContent = "";
        await refresh();
      } catch (error) { $("error").textContent = error.message; }
    };
    row.append(text, button);
    return row;
  }));
}

async function refresh() {
  try {
    render(await api("GET", "api/outage"));
    show(true);
  } catch (error) { $("error").textContent = error.message; }
}

$("login").onsubmit = async (event) => {
  event.preventDefault();
  $("error").textContent = "";
  try {
    const response = await fetch("login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: $("username").value, password: $("password").value,
      }),
    });
    if (!response.ok) throw new Error("Login failed");
    sessionStorage.setItem(KEY, (await response.json()).token);
    $("password").value = "";
    await refresh();
  } catch (error) { $("error").textContent = error.message; }
};
$("logout").onclick = () => logout();
if (sessionStorage.getItem(KEY)) refresh();
setInterval(() => { if (!$("panel").hidden) refresh(); }, 3000);
</script>
</body>
</html>
"""
