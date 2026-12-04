"""The ``/outage`` endpoints: admin-only switches for simulated downtime.

``POST /{service}`` takes a service down, ``DELETE /{service}`` brings
it back, ``GET /status`` reports the switches and ``GET /`` serves a
small page that toggles them with a button per service. Every route
requires an authenticated admin, using the same Basic or Bearer
authentication as the rest of the API; a readonly or plain write user
gets a 403.

The switches feed :mod:`vulquantafs.utils.outage`; the backends refuse
their calls with the errors a real outage produces, so the existing
failover, replication and heal logic treats a flip exactly like the
real thing.
"""

import base64
import logging
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

from vulquantafs.auth import auth_basic, auth_bearer
from vulquantafs.utils.outage import SERVICES, outage_switch

logger = logging.getLogger(__name__)

_UNAUTHORIZED_HEADERS = {
    "WWW-Authenticate": 'Basic realm="VulquantaFS", Bearer realm="VulquantaFS"'
}

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VulquantaFS outage simulation</title>
<style>
  body { font-family: system-ui, sans-serif; max-width: 640px;
         margin: 4rem auto; padding: 0 1rem; color: #e6e6e6;
         background: #18181b; }
  h1 { font-size: 1.4rem; }
  .service { display: flex; align-items: center;
             justify-content: space-between; padding: 0.9rem 1.1rem;
             margin: 0.6rem 0; border: 1px solid #3f3f46;
             border-radius: 0.5rem; }
  .service.down { border-color: #ef4444; background: #450a0a; }
  button { padding: 0.45rem 0.9rem; border-radius: 0.375rem;
           border: 1px solid #71717a; background: #27272a;
           color: inherit; cursor: pointer; font-size: 0.9rem; }
  button:hover { background: #3f3f46; }
</style>
</head>
<body>
<h1>Outage simulation</h1>
<p>Take a backing service down or bring it back. While a service is
down, its calls fail immediately exactly as in a real outage; the
existing failover and replication logic takes over, and everything
catches up once the outage is lifted.</p>
<div id="services">Loading&hellip;</div>
<script>
const labels = { telegram: "Telegram", discord: "Discord",
                 github: "GitHub", gitlab: "GitLab" };
async function refresh() {
  const r = await fetch("status");
  if (!r.ok) {
    document.getElementById("services").textContent =
      "Failed to load status (" + r.status + ")";
    return;
  }
  const status = await r.json();
  const box = document.getElementById("services");
  box.innerHTML = "";
  for (const [svc, down] of Object.entries(status)) {
    const row = document.createElement("div");
    row.className = "service" + (down ? " down" : "");
    const name = document.createElement("span");
    name.textContent = (labels[svc] || svc) + (down ? " \u2014 down" : " \u2014 up");
    const btn = document.createElement("button");
    btn.textContent = down ? "Lift outage" : "Simulate outage";
    btn.onclick = async () => {
      const resp = await fetch(svc, { method: down ? "DELETE" : "POST" });
      if (resp.ok) refresh();
      else resp.text().then((t) => alert(t));
    };
    row.append(name, btn);
    box.append(row);
  }
}
refresh();
</script>
</body>
</html>
"""


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(401, detail, headers=_UNAUTHORIZED_HEADERS)


def _authenticated_user(request: Request) -> Any:
    """The user behind the request, via the API's Basic/Bearer schemes."""
    header = request.headers.get("Authorization")
    if not header:
        raise _unauthorized("Authorization header is missing")
    try:
        if header.startswith("Bearer "):
            return auth_bearer(header[7:])
        if header.startswith("Basic "):
            credentials = base64.b64decode(header[6:]).decode("utf-8")
            username, password = credentials.split(":", 1)
            return auth_basic(username, password)
        raise _unauthorized("Unsupported authentication method")
    except HTTPException:
        raise
    except Exception as ex:
        raise _unauthorized(str(ex))


def require_admin(request: Request) -> None:
    """FastAPI dependency: every route here is admin-only."""
    user = _authenticated_user(request)
    if not user.admin:
        raise HTTPException(403, "Only admins may simulate outages")


def create_outage_app() -> FastAPI:
    app = FastAPI(dependencies=[Depends(require_admin)])

    @app.get("/", response_class=HTMLResponse)
    async def page():
        return HTMLResponse(_PAGE)

    @app.get("/status")
    async def status():
        switch = outage_switch()
        return {service: switch.is_down(service) for service in SERVICES}

    @app.post("/{service}")
    async def take_down(service: str):
        if service not in SERVICES:
            raise HTTPException(404, f"Unknown service '{service}'")
        if outage_switch().set_down(service, True):
            logger.warning("Simulated outage of %s started", service)
        return {"service": service, "down": True}

    @app.delete("/{service}")
    async def lift(service: str):
        if service not in SERVICES:
            raise HTTPException(404, f"Unknown service '{service}'")
        if outage_switch().set_down(service, False):
            logger.warning("Simulated outage of %s lifted", service)
        return {"service": service, "down": False}

    return app
