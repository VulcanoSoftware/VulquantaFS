---
sidebar_position: 9
title: Resource limits and shutdown
description: The soft RAM budget, graceful shutdown on Ctrl+C, and the startup report.
---

# Resource limits and shutdown

## Soft RAM budget

```yaml
vulquantafs:
  memory:
    max_mb: 1024
    defer_timeout_s: 30
```

This is a **soft budget**, not a hard limit. While the process uses less than `max_mb`, everything runs as usual. At or above it, *new* uploads (WebDAV and SFTP) wait until usage falls below 90% of `max_mb`; transfers already running continue, and downloads are not delayed. After `defer_timeout_s` a waiting upload proceeds anyway, so a budget that is too small slows VulquantaFS down but never makes it hang or kills it. `GET /api/memory` shows `max_mb`, `resident_mb`, `over_budget`, `deferred_operations`, `defer_timeouts`, `waiting_now` and `reclaims`.

Independently of new uploads, VulquantaFS checks its memory every 5 seconds. When it is over `max_mb`, or has grown by 256 MiB since the last check that reclaimed memory (also without a budget), it runs a garbage collection and hands freed memory back to the operating system, at most every 30 seconds; `reclaims` counts how often. This matters during long downloads or background replication, which never ask for admission: without it they could carry the process past the budget and into the hard limit of the container.

A known limitation: SFTP checks an exclusive create (or that a file exists) when the file is opened, but the upload itself starts at the first write. A WebDAV client can create or replace the same path in between. This race exists without the budget too; a deferred upload only widens the window. Avoid writing the same path through SFTP and WebDAV at the same time.

What the budget cannot do: stop memory that is already in use, or bound the memory of a single very large operation. Use an operating-system limit as the hard ceiling, set higher than `max_mb`:

- Docker: `docker run --memory 2g ...` or `mem_limit: 2g` in Compose.
- systemd: `MemoryMax=2G` in the unit.

## Graceful shutdown

One `Ctrl+C` (SIGINT) or `SIGTERM` starts an orderly shutdown with a message per step:

1. Wait for running transfers to finish.
2. Flush pending operations.
3. Close the backend connections.
4. Clean up resources.

The whole sequence is bounded by `vulquantafs.shutdown_timeout_s` (default `8`, under Docker's default 10 s stop grace period). While there is time for it, every later step keeps 2 s of the budget, so a long upload cannot leave no time to flush and close; when less is left, the remaining steps share what there is. The final write of listing stats may take at most half of the flush step's share, so each file system's metadata close (the final push of pending metadata) always starts; the background replication and healing workers stop first, side by side, within a third of the step's share; a metadata close that overruns the step is cancelled, but one that then still finishes its final push is waited for before the backends close, as long as the flush step's share lasts (and at most what the shutdown has left, less 1 s for the remaining steps); a push still running after that is logged and may fail; file systems flush side by side. A step cut off by its share is reported, not waited for: raise `shutdown_timeout_s` (and Docker's stop grace period) if your stores need longer. Waiting for the last log lines to be written afterwards takes what is left of the budget, and at most 0.5 s more when it is used up. That bounds the wait, not necessarily the exit: a log output that stays blocked (a stalled terminal or log pipe) can still delay it. A second signal forces an immediate exit with status 130.

The default fits Docker's default 10 s grace period. If you raise `shutdown_timeout_s`, make the stop grace period longer than it, or Docker will send SIGKILL first:

```yaml
services:
  vulquantafs:
    stop_grace_period: 30s
```

systemd needs `TimeoutStopSec=30` in the unit for the same reason.

One thing may take longer than `shutdown_timeout_s`: a [GitLab access token](./gitlab-tokens.md) that is being renewed at that very moment. No renewal starts after the signal, but one already sent is waited for, because GitLab's answer holds the only copy of the new token. This normally takes a second, and longer when GitLab is slow; the log says so. The wait ends when GitLab sends nothing for a minute, so it has no fixed maximum. A longer stop grace period (such as `stop_grace_period: 90s`) makes it less likely that the token is lost, but no period rules it out.

## Startup report

At start, a report in the style of fastfetch shows the version, commit, build, Python and platform, the data directory, the listening addresses, the enabled backends, stores and file systems, the proxy overview, the memory budget, the measured [internet speed](./internet-speed.md) with the limits in effect, and the effective configuration. Secrets (tokens, passwords, hashes, proxy credentials) are redacted centrally by key name, and known secret values are also scrubbed from text. Values that are not available, such as the commit in a build without git, show as `unknown`.
