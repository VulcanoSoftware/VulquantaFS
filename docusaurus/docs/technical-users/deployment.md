---
sidebar_position: 2
title: Deployment & Self-Hosting Guide
description: How to deploy VulquantaFS using Docker, Docker Compose, systemd, or bare metal.
---

# 🚀 Deployment & Self-Hosting Guide

VulquantaFS can be deployed using **Docker**, **Docker Compose**, **systemd**, or directly on bare-metal Linux.

---

## Environment Variables

VulquantaFS reads configuration and environment settings from standard environment variables:

| Variable | Default Value | Description |
|---|---|---|
| `VULQUANTAFS_DATA_DIR` | `~/.vulquantafs` (`/home/vulquantafs/.vulquantafs` inside Docker) | Path to persistent data directory (holds sessions, host keys, queue files, cache). |
| `VULQUANTAFS_CONFIG_FILE` | `config.yaml` (resolved relative to `VULQUANTAFS_DATA_DIR`) | Name of the YAML configuration file. |
| `VULQUANTAFS_EVENT_LOOP` | `asyncio` | Event loop shared by HTTP, SFTP and the storage clients. Set to `uvloop` to opt back into the previous loop; if uvloop is unavailable, startup falls back to `asyncio` with a warning. |

The encryption passphrase is not read from a fixed environment variable; it is resolved through the `encryption` section of `config.yaml`, in this priority order: `passphrase_env` (the *name* of an environment variable to read, e.g. `VULQUANTAFS_MASTER_PASSPHRASE`), `passphrase_file` (a file containing the passphrase, useful for systemd `LoadCredential`), or inline `passphrase` (development only). The examples below assume `passphrase_env: "VULQUANTAFS_MASTER_PASSPHRASE"` as set in the bundled `demo-config.yaml`.

*(Note: the legacy `TGDCFS_DATA_DIR`/`TGDCFS_CONFIG_FILE` variables of the pre-rebrand releases and the older `TGFS_DATA_DIR`/`TGFS_CONFIG_FILE` ones are still read, with a deprecation warning).*

### Upgrading a tgdcfs deployment

VulquantaFS reads what tgdcfs wrote: a `config.yaml` with a top-level `tgdcfs:`
block loads as `vulquantafs:` (with a deprecation warning), and encrypted
metadata blobs, Telegram overflow markers and the master salt keep opening.
Nothing has to be re-encrypted or migrated.

What does change is where the files live. Outside Docker, the default data
directory is `~/.vulquantafs`; if that directory does not exist yet and
`~/.tgdcfs` does, the old directory is used in place, so `master.salt`,
sessions and cache stay where they are. Move it to `~/.vulquantafs` when
convenient and keep `master.salt` with it -- a new salt means a new master key.

In Docker the image pins the data directory and runs as a different user, so
remap the volume from the old path to `/home/vulquantafs/.vulquantafs`:

```diff
 docker run -d \
   --name vulquantafs \
-  -v ~/.tgdcfs:/home/tgdcfs/.tgdcfs \
-  -v "$PWD/config.yaml:/home/tgdcfs/.tgdcfs/config.yaml:ro" \
+  -v ~/.tgdcfs:/home/vulquantafs/.vulquantafs \
+  -v "$PWD/config.yaml:/home/vulquantafs/.vulquantafs/config.yaml:ro" \
   <namespace>/vulquantafs:latest
```

The same applies to the compose file: keep the host directory (and with it
`master.salt`) and change only the container path.

---

## 1. Docker Deployment (Recommended)

Official Docker images are published to two registries under the publishing namespace of the repository that built them (for this repository: the `DOCKERHUB_NAMESPACE` repository variable, or the GitHub owner by default):

- **Docker Hub** (needs the `DOCKERHUB_USERNAME`/`DOCKERHUB_TOKEN` secrets):
  - Backend image: `<namespace>/vulquantafs:latest`
  - Frontend image: `<namespace>/vulquantafs-fe:latest`
- **GHCR** (always, with the repository's own `GITHUB_TOKEN`):
  - Backend image: `ghcr.io/<owner>/<repo>/vulquantafs:latest`
  - Frontend image: `ghcr.io/<owner>/<repo>/vulquantafs-fe:latest`

The images are identical; pull from whichever registry you prefer. The config
generator (linked under **Project Links** in the page footer) lets you pick the
registry and the container engine (Docker or Podman) in its command panel. The `docker run` and `docker compose` commands below work the same under Podman: replace `docker` with `podman` and run the compose file with `podman-compose`.

> **Note**: a GHCR package created by the workflow starts **private**. To let anyone pull it without a `docker login ghcr.io`, open the package's *Package settings* on GitHub and change its visibility to public.

### Running with `docker run`

The image ships no configuration, so mount your `config.yaml` into the data directory (see the [configuration reference](./configuration.md)):

```bash
docker run -d \
  --name vulquantafs \
  --restart unless-stopped \
  -p 1900:1900 \
  -p 2222:2222 \
  -e VULQUANTAFS_MASTER_PASSPHRASE="your-long-secret-passphrase" \
  -v ~/.vulquantafs:/home/vulquantafs/.vulquantafs \
  -v "$PWD/config.yaml:/home/vulquantafs/.vulquantafs/config.yaml:ro" \
  <namespace>/vulquantafs:latest
```

---

## 2. Docker Compose Deployment

Here is a production-ready `docker-compose.yml` including both the backend server and frontend nginx container:

```yaml
version: "3.8"

services:
  vulquantafs:
    image: <namespace>/vulquantafs:latest
    container_name: vulquantafs
    restart: unless-stopped
    ports:
      - "1900:1900"   # WebDAV & Manager API
      - "2222:2222"   # SFTP
    environment:
      - VULQUANTAFS_MASTER_PASSPHRASE=${VULQUANTAFS_MASTER_PASSPHRASE}
    volumes:
      - ./data:/home/vulquantafs/.vulquantafs
      - ./config.yaml:/home/vulquantafs/.vulquantafs/config.yaml:ro

  frontend:
    image: <namespace>/vulquantafs-fe:latest
    container_name: vulquantafs-fe
    restart: unless-stopped
    ports:
      - "8080:80"
    depends_on:
      - vulquantafs
```

Store your passphrase in a `.env` file alongside `docker-compose.yml`:
```env
VULQUANTAFS_MASTER_PASSPHRASE=your-secure-random-passphrase
```

---

## 3. systemd Service Deployment

For native Linux host deployments, use systemd credentials for safe passphrase handling.

1. Create a service user and directory:
```bash
sudo useradd -m -s /bin/bash vulquantafs
sudo mkdir -p /etc/vulquantafs ~/.vulquantafs
```

2. Store passphrase securely in `/etc/vulquantafs/master.passphrase`:
```bash
echo "your-secure-passphrase" | sudo tee /etc/vulquantafs/master.passphrase
sudo chmod 0400 /etc/vulquantafs/master.passphrase
```

3. Create systemd unit file `/etc/systemd/system/vulquantafs.service`:
```ini
[Unit]
Description=VulquantaFS Cloud Storage Bridge
After=network.target

[Service]
Type=simple
User=vulquantafs
WorkingDirectory=/home/vulquantafs
LoadCredential=master_passphrase:/etc/vulquantafs/master.passphrase
ExecStart=/home/vulquantafs/.venv/bin/python main.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

4. Point the passphrase at the credential in `$VULQUANTAFS_DATA_DIR/config.yaml`:
```yaml
encryption:
  enabled: true
  passphrase_file: /run/credentials/vulquantafs.service/master_passphrase
```

5. Enable and start service:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now vulquantafs
```

---

## Stopping the Server

`Ctrl+C` or `SIGTERM` (`docker stop`, `systemctl stop`) shuts down in order: open requests get 10 s, then file systems flush their metadata and every connection is closed, with a log line per step. A second `Ctrl+C` drops open connections, a third exits at once.

Docker kills a container after 10 s by default, which can cut this short. Give it more time with `docker run --stop-timeout 90 …`, or in compose:

```yaml
services:
  vulquantafs:
    stop_grace_period: 90s
```

The server also limits itself to 32 concurrent SFTP sessions (further connections are refused), 8 streaming SFTP uploads at a time and 128 Telegram requests in flight. The upload limit is soft: a transfer that waits more than 15 s for a slot proceeds anyway, so that it can never deadlock.

---

## Memory

`memory.max_mb` in the config sets how much RAM the server aims to stay under. Inside the process that is a soft limit: near it the server frees memory and holds back new uploads and sessions, but it never cuts off work that is already running. The container engine can enforce the same number as a hard cap, which is what actually bounds the memory of the deployment:

```bash
docker run -d \
  --name vulquantafs \
  --memory=2048m --memory-swap=2048m \
  ...
```

```yaml
services:
  vulquantafs:
    mem_limit: 2048m
    memswap_limit: 2048m
```

A `--memory-swap` equal to `--memory` (compose: `memswap_limit`) leaves the container no swap, so the server frees memory instead of swapping — a swapped-out server serves far slower than one that gives up its unused pages. The config generator writes both flags from the value you enter next to the run and compose commands.

Count on at least 1500 MB with several bots, and leave room for the operating system on top. A limit below what the server needs does not crash it: it stays above the soft limit and logs that it needs more.

---

## TLS

The HTTP server (WebDAV, Manager API, `/login`) has no TLS settings. Terminate TLS in a reverse proxy in front of port `1900` if clients connect over untrusted networks. SFTP is encrypted by SSH itself.

---

## Data Directory Structure

Inside `$VULQUANTAFS_DATA_DIR` (e.g. `/home/vulquantafs/.vulquantafs`), VulquantaFS maintains:

```
.vulquantafs/
├── config.yaml               # Server configuration
├── bot.session               # Telethon Telegram bot session
├── master.salt               # 16-byte Argon2id salt (CRITICAL: DO NOT DELETE)
├── sftp_host_key             # Generated ed25519 SSH host key
├── sftp_authorized_keys/     # User public key files (when authorized_keys_dir is configured)
├── replication_queue.json    # Persistent pending replication queue
├── cache/                    # Local cache files & block maps
└── cache/index.json          # Cache index database
```

> ⚠️ **CRITICAL BACKUP NOTICE**: Always back up `config.yaml`, `master.salt`, and `sftp_host_key`. Losing `master.salt` renders encrypted files permanently unrecoverable even with the correct passphrase!
