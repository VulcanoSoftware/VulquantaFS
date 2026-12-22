---
sidebar_position: 10
title: Outage status page
description: An administrator page to announce simulated service outages for Telegram, Discord, GitHub and GitLab.
---

# Outage status page

`/outage` on your server is a page where administrators set a status for each of the four services: `operational`, `degraded`, `partial_outage`, `major_outage` or `maintenance`, optionally with a message and an estimated resolution (ETA). When the ETA is reached, the service goes back to `operational` by itself (the history records it as resolved automatically), so a simulated outage can end at a set time; an ETA must lie in the future. A start time schedules the outage instead of starting it at once: the server itself starts it then and ends it at its ETA, checked every second, so it works with the page closed and survives a restart (a window that passed entirely while the server was stopped is not started). The ETA must follow the start. Any later change of the service replaces a pending schedule, and restoring operational cancels it. While an administrator's change is being saved, a start or end that falls due waits until the save is done (normally a fraction of a second). The page shows times in your browser's local time zone, with the local time now next to the start and end fields, and redraws when a start or an ETA is reached. Changes are kept with their history (who, when, what) in `outage_state.json` in the data directory.

**The statuses have real effect on this server.** While a service is not operational, every call VulquantaFS makes to it behaves as in a real outage, so you can watch how transfers, retries, mirrors and failover react without waiting for one:

| Status | Effect on VulquantaFS's calls to the service |
|---|---|
| `degraded` | every call is delayed by 1.5 s |
| `partial_outage` | about half of the calls fail, the rest are delayed |
| `major_outage`, `maintenance` | every call fails |

A failing call raises the same error the real client raises when the service cannot be reached (for Telegram: a store that does not answer), including mid-transfer: a download or upload that is running when you set the status fails at its next request. Deleting messages is simulated the same way: a refused deletion fails like any other call. VulquantaFS does not retry a failed delete by itself, so a deletion the simulation refuses is also kept and carried out once the service is operational again (checked every 2 s, in order, per service, per request — a large Discord deletion keeps its progress, and a kept bulk deletion that Discord would no longer accept (messages too old by then) is carried out message by message; an outage declared meanwhile pauses the rest, and one that takes longer than 60 s is kept and tried again), or at the latest during a graceful shutdown, also after the final metadata writes; the log says when a deletion is kept and when kept deletions are carried out. A crash or kill before that loses them, and that data then stays in Telegram or Discord, as after a real failed delete. The log says once per service and status that a simulated outage is in effect. Statuses are saved and survive a restart, but they take effect only once the server is up: logins and the other startup calls are never refused by a simulation, so a saved outage can never keep `/outage` itself from coming up to clear it. Only this VulquantaFS process is affected: the services, other programs and the network are untouched, and setting the service back to `operational` ends it at once. A real outage is not detected or written into these statuses.

Use it on a test server or at a quiet moment: on a production server a simulated major outage of your only backend makes uploads and downloads fail for real. To keep the page for announcements only, set `vulquantafs.outage_impact: false`.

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
- The public `GET /api/outage` shows only the status, message, ETA and times, and a pending schedule (status, message, start, ETA) without who set it.

## API

See [Management API](./management-api.md#4-memory--outage-status). The public viewer on the web frontend at `/outage` reads `GET /api/outage` of any server URL you enter.
