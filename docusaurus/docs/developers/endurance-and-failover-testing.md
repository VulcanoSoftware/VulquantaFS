---
sidebar_position: 4
title: Endurance & Failover Testing
description: Manual bulk-transfer and simulated-outage procedure to run before opening a pull request.
---

# 🌊 Endurance & Failover Testing

The unit suite (`tests/`) proves each subsystem in isolation, and the [system tests](./testing-and-qa.md) run the whole server against fake services. Neither can prove that twenty thousand files survive the real Telegram, Discord and GitHub, with their rate limits, or a five-minute outage of one of them. Those runs are done by hand, and this page is the procedure for them.

Run it before opening a pull request that touches transfers, caching, replication, metadata stores, or anything in `vulquantafs/backends/`. The bulk retests mentioned in `CHANGELOG.md` follow this page.

---

## What this procedure covers

| Phase | Question it answers |
| :--- | :--- |
| [Bulk correctness](#phase-1--bulk-transfer-correctness) | Do large batches and multi-gigabyte files arrive byte-for-byte intact over SFTP and WebDAV? |
| [Outage resilience](#phase-2--outage-resilience) | Does a running transfer survive a backend outage, and does it recover afterwards? |
| [Analysis](#phase-3--analysis) | Do the client and server logs agree that everything succeeded? |

Unit tests already cover the failover logic itself (`tests/vulquantafs/core/test_write_failover.py`, `test_fd_read_outage.py`, `test_metadata_store_failover.py`). What they cannot cover is the wiring: a real client, a real protocol server, real stores, real rate limits.

---

## Before you start

- **A dedicated test setup.** Its own `config.yaml`, its own channels and metadata repositories, and nothing else on it. These runs fill stores until you clean them up, and one of them cuts the host off the internet.
- **Enough disk.** The bulk set alone is 20 000 × 512 KB ≈ 10 GB, on both sides of the transfer, plus 5 GB and 10 GB for the large-file runs.
- **Log capture.** Send the server output to a file before you start — `docker logs -f vulquantafs > server.log 2>&1`, or `journalctl -u vulquantafs -f > server.log`. You will read these afterwards.
- **Root on the host.** The outage scripts manipulate `iptables`.
- **Time.** A full pass takes hours, most of it waiting.

> ⚠️ **Do not run the outage scripts on a machine you also work on.** `internet-block` cuts everything except loopback, the LAN and inbound SSH. Use a VM, a spare host, or a machine you are willing to lose network access on for a few minutes.

---

## Generating test files

### Bulk File Forge

[Bulk File Forge](https://github.com/VulcanoSoftware/bulk-file-forge) is the companion tool for exactly this job: a cross-platform desktop generator that writes thousands of random files in seconds, with a live MB/s readout. Pick the output folder, the file count, the size (or a min/max range), an extension and a data mode, then hit **Generate**. It also supports naming patterns, batch subfolders with a max files per folder, and a safe cancel. Ready-to-run Windows, Linux and macOS binaries are on its [Releases](https://github.com/VulcanoSoftware/bulk-file-forge/releases) page.

Use its **Random bytes (secure)** mode for data that should behave like real, incompressible content. **Zero-filled** or **Repeating pattern** are faster but make part boundaries and rate limits the only interesting thing being measured.

A profile that matches this page:

| Setting | Value |
| :--- | :--- |
| Files | `20000` |
| Size | fixed `512` KB |
| Extension | `.bin` |
| Data mode | Random bytes (secure) |
| Naming | prefix + index |

Then a second batch of five files at `1` GB, and a third of one file at `10` GB.

### Without the forge

Shell equivalents, if you would rather script it:

```bash
# 20 000 files of 512 KB
mkdir -p bench/512kb && cd bench/512kb
seq -w 1 20000 | xargs -P 8 -I{} sh -c 'head -c 524288 /dev/urandom > "f{}.bin"'

# 5 files of 1 GB and 1 file of 10 GB
mkdir -p ../large && cd ../large
for i in 1 2 3 4 5; do dd if=/dev/urandom of="big$i.bin" bs=1M count=1024 status=none; done
dd if=/dev/urandom of="huge.bin" bs=1M count=10240 status=none
```

`dd` from `/dev/urandom` is slow for ten gigabytes; `fallocate -l 10G huge.bin` is instant but produces zeros, which is a weaker test than random data.

### Keep a manifest

Hash the source set once, before uploading, and verify the download against it:

```bash
cd bench
find . -type f -print0 | sort -z | xargs -0 sha256sum > ../bench.sha256
```

Comparing hashes of zipped folders, as a shortcut, is unreliable: a zip stores timestamps and entry order, so identical content can produce different archive hashes. A per-file manifest has no such problem and tells you exactly which file broke.

---

## Phase 1 — Bulk transfer correctness

Run the whole matrix once over each protocol, without touching the network.

| Protocol | Files | Direction |
| :--- | :--- | :--- |
| SFTP | 20 000 × 512 KB | upload, then download |
| SFTP | 5 × 1 GB | upload, then download |
| SFTP | 1 × 10 GB | upload, then download |
| WebDAV | 20 000 × 512 KB | upload, then download |
| WebDAV | 5 × 1 GB | upload, then download |
| WebDAV | 1 × 10 GB | upload, then download |

The 512 KB set is deliberately sized: it matches the default `upload_part_size_kb` of `512`, so every file is exactly one Telegram part and the run exercises per-file overhead — metadata writes, directory listings, SFTP handle churn — rather than chunking. The 10 GB file is the opposite: at Telegram's default 2 GB part size it spans five parts, and at Discord's 10–20 MB attachment limit it spans hundreds, so it is the run that finds an off-by-one in a part boundary.

After each download:

```bash
cd downloaded && sha256sum --quiet -c ../../bench.sha256
```

No output means every file matched. Then check the file count and total size, because a truncated batch and a lost batch can look alike:

```bash
find downloaded -type f | wc -l
du -sb downloaded
```

Only continue to Phase 2 when the whole matrix comes back clean. An outage test on top of a broken transfer tells you nothing.

---

## Phase 2 — Outage resilience

The point is not to see whether the transfer errors out — it will — but whether it picks itself up, on its own, without a resend and without losing bytes.

### Setting up a Debian test machine

The scripts are plain Bash on top of `iptables`, so any recent Debian (or Ubuntu) works. A throwaway VM is the best choice; a spare laptop that you can reach with a keyboard also does. These steps assume Debian 12 or newer and a user with `sudo`.

**1. Install what the scripts need.**

```bash
sudo apt update
sudo apt install -y git curl iptables ca-certificates
```

- `iptables` provides both `iptables` and `ip6tables`. On Debian 11 and newer it runs on top of nftables; the scripts work the same.
- `curl` fetches the Telegram and GitHub address lists. Without a network the scripts fall back to a built-in Telegram list and the resolved hostnames, so run `block` while the machine is still online.
- `getent` (part of `libc-bin`) and `systemd-run` (part of `systemd`) are already there on a default Debian install. `systemd-run` is only used by `internet-block` for its automatic release.

**2. Install VulquantaFS on the same machine and capture its log.** The block applies to the whole host, so the server has to run on the machine you block (or on a host that routes through it). With Docker, both the host's own traffic (`OUTPUT`) and the containers' traffic (`FORWARD`) are covered, because the chains are hooked into both.

```bash
sudo apt install -y docker.io
git clone https://github.com/VulcanoSoftware/VulquantaFS.git
cd VulquantaFS
```

Then start the server as described in the [deployment guide](../technical-users/deployment.md), with `2>&1 | tee server.log` or `docker logs -f` so the output is kept. For these runs, add `-e VULQUANTAFS_MEMORY_MONITOR=1` to see how memory behaves during an outage.

**3. Make the scripts executable and run them as root.** Automatic and emergency recovery run the scripts directly, not through Bash, so they must be executable. Set the bit once, before the first block:

```bash
chmod +x scripts/*-block
```

Run them from the repository root, so that `scripts/telegram-block` resolves (as in the next step), and use `sudo` (a plain user is refused with "Draai als root (sudo)").

**4. Check that a block really works, then release it.** Do this once before the first real run:

```bash
curl -m 5 -sS -o /dev/null https://api.telegram.org && echo "reachable before the block"   # must say so
sudo scripts/telegram-block block
sudo iptables -S TGBLOCK | head                    # the chain exists and has rules
curl -m 5 -sS -o /dev/null https://api.telegram.org; echo "curl exit code: $?"
sudo scripts/telegram-block unblock
curl -m 5 -sS -o /dev/null -w '%{http_code}\n' https://api.telegram.org   # reachable again
```

Only a blocked host counts as a pass: curl exit code `28` (timeout after 5 seconds, `MODE=DROP`) or `7` (connection refused, `MODE=REJECT`). Exit code `6` means the name did not resolve, which says nothing about the firewall: fix DNS and run the check again. If the first `curl` did not succeed, the test proves nothing either. If the `curl` still succeeds while blocked, the host may reach the address over IPv6 or a proxy; check `sudo ip6tables -S TGBLOCK` and your proxy settings.

**5. Keep a way back in.** Before the first `internet-block`, make sure of the following:

- You are connected over SSH on the port in `SSH_PORT` (default `22`), or you have a console on the VM. `internet-block` leaves loopback, the LAN and that SSH port open, nothing else.
- Your SSH route counts as "LAN". `internet-block` only passes private ranges (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, link-local and multicast). A VPN address such as Tailscale's `100.x.y.z` is *not* among them, so an SSH session over it is cut off until the automatic release fires. Use the machine's LAN address, or a console.
- `AUTO` is not `0`. The default of 15 minutes schedules an `unblock` through `systemd-run`, so a forgotten block releases itself. Check that the script did not print a warning about the scheduling: if `systemd-run` failed, the block stays until you release it yourself with the emergency release below.
- You know the emergency release, which removes every chain the scripts create and is safe to run when nothing is blocked:

```bash
for s in telegram discord gh gitlab internet dns; do sudo scripts/$s-block unblock; done
```

If a script was interrupted and the chains are left behind, `sudo iptables -L -n | grep BLOCK` shows what remains. A reboot also clears them, since the rules are not saved.

### The scripts

`scripts/` contains one blocker per backend. Each takes `block` or `unblock`, builds an `iptables`/`ip6tables` chain, and removes it again on `unblock`.

| Script | Blocks | Chain |
| :--- | :--- | :--- |
| `scripts/telegram-block` | Telegram CIDR ranges, resolved Telegram hosts | `TGBLOCK` |
| `scripts/discord-block` | Discord domains and their resolved addresses | `DCBLOCK` |
| `scripts/gh-block` | GitHub meta ranges, `api.github.com`, `raw.githubusercontent.com`, `ghcr.io` | `GHBLOCK` |
| `scripts/gitlab-block` | GitLab domains and resolved addresses (set `GITLAB_HOSTS` for self-hosted) | `GLBLOCK` |
| `scripts/internet-block` | Everything except loopback, LAN and SSH | `NETBLOCK` |
| `scripts/dns-block` | Outbound DNS (UDP/TCP 53 and 853), leaving the local stub resolver alone | `DNSBLOCK` |

```bash
sudo scripts/telegram-block block
sudo scripts/telegram-block unblock
```

Two environment variables matter:

- `MODE=DROP` (the default) silently drops packets, which is what a real outage looks like from the client: connections hang until a timeout fires. `MODE=REJECT` answers with an ICMP error instead, so failures arrive in milliseconds. Use `REJECT` while you are iterating on a failure, `DROP` for the final run.
- `internet-block` also takes `AUTO=<minutes>` (default `15`, `0` disables) and schedules its own `unblock` through `systemd-run`, so a forgotten block cannot strand the host. `SSH_PORT` (default `22`) is left open so an inbound SSH session keeps answering.

> ⚠️ `scripts/github-block` does not exist — the GitHub blocker is `scripts/gh-block`. All six need root, and all six affect the whole host, not just VulquantaFS.

### The schedule

Run one outage per transfer, never two at once, and give VulquantaFS time to recover in between. A stopwatch is the simplest way to keep the timing honest; the intervals below are guidance, not protocol.

For the 20 000-file sets, where a transfer takes tens of minutes:

| Run | Block | At | Release at |
| :--- | :--- | :--- | :--- |
| upload 20 000 × 512 KB | telegram | 5 min | 10 min |
| upload 20 000 × 512 KB | discord | 15 min | 20 min |
| upload 20 000 × 512 KB | github | 25 min | 30 min |
| upload 20 000 × 512 KB | gitlab | 35 min | 40 min |

Repeat the same four runs for the download direction. For the 5 × 1 GB and 1 × 10 GB sets the transfers are shorter, so the windows shrink to 1–2, 3–4, 5–6 and 7–8 minutes.

The rules that matter more than the exact numbers:

1. Block well after the transfer starts, so there is progress to lose.
2. Release before the client gives up on the whole session.
3. Wait for the queue to drain — replication backfill, metadata heal — before the next block. `/api/replication/queue` and `/api/redundancy` tell you when it is quiet.
4. Verify hashes again afterwards. Surviving an outage is not the same as arriving intact.

A client that shows an error and then retries is a pass. A client that hangs forever, or a server that stays wedged after the network comes back, is the failure this phase exists to find.

---

## Phase 3 — Analysis

### Server log

Read it; do not just grep for `Traceback`. What a healthy run looks like:

- The transfer completes for every file, with retries and backoff visible around the outage window and nothing else.
- No unhandled traceback, no task that stays pending forever.
- Metadata writes catch up after the outage — a missed push is logged and repaired by the heal worker, which is expected, but the heal has to actually happen.
- The replication queue drains to empty.

### Management API

Useful while the run is going and right after:

```bash
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:1900/api/filesystems
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:1900/api/replication/queue
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:1900/api/redundancy
```

`primary_dead` on `/api/filesystems` should flip to `true` while the primary is blocked and clear within a minute of the release — it is a 60-second circuit breaker, not a live probe. A queue item that stays failed long after the network is back is a bug; `POST /api/replication/retry` clears the backoff if you want to confirm it recovers.

### Client

- FileZilla, Cyberduck, WinSCP and `rclone` all report per-file errors; none of them should still be "connecting" minutes after `unblock`.
- FileZilla drops a session after 20 seconds of silence, so a slow metadata commit during the outage can look like a client-side disconnect. That is the client's timeout, not necessarily a server bug — check the server log for the write that landed afterwards.

---

## Passing criteria

- [ ] All six Phase 1 transfers complete, with matching SHA-256 manifests, file counts and total sizes.
- [ ] Every Phase 2 run completes after each simulated outage, in both directions, for both protocols.
- [ ] Hashes match again after every outage run.
- [ ] Server log has no unhandled traceback and no queue item stuck in a failed state.
- [ ] `primary_dead` clears, and the replication queue drains, without manual intervention.
- [ ] No test data, config change or firewall chain is left behind: `sudo scripts/<name>-block unblock`, and verify with `sudo iptables -S`.

If all of that holds, the code is working. Open the pull request and say which matrix you ran.

---

## Reporting a failure

Include the run (protocol, file set, direction, which backend was blocked and when), the server log around the failure, the client error, and whether the transfer recovered or needed a resend. That is usually enough to reproduce it without repeating the whole matrix.
