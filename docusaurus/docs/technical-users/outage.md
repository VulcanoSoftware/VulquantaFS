---
sidebar_position: 10
title: Outage status page
description: An administrator page to announce simulated service outages for Telegram, Discord, GitHub and GitLab.
---

# Outage status page

`/outage` on your server is a page where administrators set a status for each of the four services: `operational`, `degraded`, `partial_outage`, `major_outage` or `maintenance`, optionally with a message and an ETA. Changes are kept with their history (who, when, what) in `outage_state.json` in the data directory.

**The statuses are announcements.** They are simulated: they never change how VulquantaFS connects, and a real outage is not detected or written into them.

## Who can use it

A user needs `admin: true` and must not be read-only:

```yaml
vulquantafs:
  users:
    alice: {password: "...", admin: true}
    bob:   {password: "...", readonly: true}
```

`admin` together with `readonly: true` is rejected at startup. A token is only honoured as admin while the user is still an administrator in the running config: remove `admin: true` (or the user) and restart, and that user's tokens lose the role, even before they expire. An admin token is also tied to the account's password: a new account that reuses the name with another password does not inherit old tokens. If the name and password are both reused, rotate the JWT secret. The config generator has an Admin checkbox for each user. Tokens issued before the upgrade carry no admin claim and are never administrators; log in again.

## Security

- The page loads for anyone (it contains no data); everything administrative is checked on the server. The login on the page uses `POST /login`, and the admin endpoints accept the resulting Bearer token only, not Basic credentials, so a browser cannot be tricked into sending them automatically.
- Changing a status needs the header `X-Requested-With: VulquantaFS` (CSRF protection) and the `version` the change was decided on. An `Origin` header is optional; when present it must match the server's host and port (or `X-Forwarded-Host` behind a reverse proxy).
- The page is served with a strict Content-Security-Policy (script nonce, no outside resources).
- The public `GET /api/outage` shows only the status, message, ETA and times.

## API

See [Management API](./management-api.md#4-memory--outage-status). The public viewer on the web frontend at `/outage` reads `GET /api/outage` of any server URL you enter.
