---
sidebar_position: 5
title: Redundancy, Mirroring & Disaster Recovery
description: Multi-channel RAID-1 style store redundancy, sync modes, replicas, and promotion runbook.
---

# 🔄 Redundancy, Mirroring & Disaster Recovery

VulquantaFS provides RAID-1 style channel redundancy. A single **File System** can mirror data across multiple Telegram and Discord channels.

---

## Aligned Copies vs Replicas

When mirroring files between stores, VulquantaFS handles differences in part limits automatically:

- **Aligned Copies**: Used when the mirror is in the same backend as the primary, or when every part of the primary fits in one message of the mirror (e.g., Telegram to Telegram, or a Discord primary to a Telegram mirror). Every message in the primary store maps 1-to-1 with a message in the mirror store (`mirrors` map).
- **Replicas**: Used when the mirror is in another backend and the primary's parts do not fit one of its messages (e.g., a 2 GiB Telegram primary mirrored to a 20 MB Discord channel). VulquantaFS cuts the file into Discord-sized pieces and tracks them in a compact `replicas` map.

---

## Replication Copy Modes (`mode`)

Configured per file system under `filesystems.<fs>.mode`:

| Mode | Behaviour | Bandwidth Cost |
|---|---|---|
| `auto` *(default)* | Attempts server-side message forwarding (`copy_from`). Falls back to streaming reupload if forwarding is unsupported or blocked. | Zero bandwidth for Telegram-to-Telegram; streaming for cross-backend. |
| `forward` | Forces server-side message forwarding (`forwardMessages`). Fails if channel has "Restrict saving content". | Zero bandwidth. |
| `reupload` | Always re-downloads and streams uploaded bytes to target mirror. | Requires double bandwidth. |

---

## Replication Sync Modes (`sync`)

Configured per file system under `filesystems.<fs>.sync`:

### 1. `inline`
- Client PUT request blocks until upload completes on primary store AND all mirror stores.
- Required if `strict: true` is set.

### 2. `background` *(default for cross-backend/reupload)*
- Client PUT request receives `201 Created` as soon as primary store write succeeds.
- Reupload tasks are added to the persistent background queue (`replication_queue.json`) and processed asynchronously by one background worker per file system, with a retry backoff after failures.
- Clients go first: background copies use at most half of a Discord store's upload slots, and at most two while clients are uploading. Files from 256 MiB on are copied one at a time beside the smaller ones.
- A large copy into a store with smaller parts is made in segments of about 200 MB. After an interruption it continues at the last finished segment, unless the server was restarted in between.

### 3. `tee`
- Bytes read from the incoming client stream are duplicated in memory to bounded branch buffers (`tee_buffer_mb`, default 64 MiB). Uploads with no declared size, such as SFTP, cap each branch buffer at 1 MiB. The SFTP close still requires a complete stored copy.
- Uploads to primary and reuploading mirrors run concurrently in parallel during the client PUT request. No local disk cache required.

### Automatic write failover

With `sync: tee` and a reuploading mirror (for example, Discord mirroring Telegram), a primary failure drops only that store from the active upload. The mirror already has the start of the file and receives the rest from the same SFTP or WebDAV request. After a mirror stores all bytes, it owns the version and the replication queue backfills the primary when it recovers. The client does not need to resend the file.

This requires at least one streaming mirror to remain writable. `inline`, `background`, and `tee` with only server-side-copy mirrors do not have another complete stream to use if the primary fails mid-upload; a fresh request can use the acting store while the primary is marked down.

A mirror whose last upload failed is not used as an acting store for the next 60 seconds either. When every mirror is down too, a new write goes to the store whose failure lies furthest back (it has had the longest to recover), which may be the primary after all, instead of failing for certain. So a short primary hiccup during a mirror outage does not fail every upload that follows, and a mirror that recovers while the primary is still down keeps taking writes. Each write makes one attempt on the store chosen for it: a failed upload is not handed on to another store in the same call (it may already have been partly consumed), the store is marked down, and the client's retry goes to the next one.

With `sync: tee` and `strict: false`, a slow primary does not hold up the end of an upload whose mirror copy is already complete: after 10 seconds more the upload completes on the mirror (logged as such), and the replication queue copies it to the primary later. This keeps a Telegram flood wait or a stalled connection from exceeding an SFTP client's patience at `close` (FileZilla gives up after 20 seconds by default). For the same reason an SFTP upload whose primary copy is complete waits at most 10 seconds for a slow mirror that is filled from the stream. (A mirror that takes a server-side copy gets it afterwards, and that copy is waited for.)

While the upload is running, a store that has taken no bytes for 15 seconds although another store is waiting for more is left out of that upload; its copy follows through the replication queue. This is logged when it happens. If all stores are equally busy (a saturated uplink), none is left out. With `strict: true` every store is waited for.

A client that is waiting for busy stores is not left in silence: every five seconds the server accepts a little more of the upload (at most 8 MB in all), so a slow store does not look like a dead connection. Over WebDAV and SFTP alike, a new file appears once it is stored completely. An upload that breaks off, or whose client stops waiting, leaves nothing behind.

After a small upload (up to 8 MB) for which a store was late or gave no answer, the next uploads wait 1 second instead of 10 for that store, for 30 seconds. Then one gets the full time again, to see whether the store is back. Without this, many small files would each wait 10 seconds during an outage.

Over WebDAV, the server also tells a waiting client that it is still busy, with an interim `100 Continue` response after 10 seconds of silence and then every 15 seconds. FileZilla 3.70.6 and later accepts nine of those per request (more than two minutes), other clients get at most five. They are not sent to older FileZilla versions, over HTTP/1.0 or through a reverse proxy, because those can take the first one for the final answer. There, raise the client's own timeout (in FileZilla: *Edit → Settings → Connection → Timeout*).

A download that finds none of its stores reachable, for example because the internet connection or the proxy is away, waits up to two minutes for FileZilla and one minute for other clients, and starts as soon as a store answers. After that the client gets `503 Service Unavailable`. Where interim responses cannot be sent, the 503 comes at once.

A download that breaks off because its store became unreachable continues from another copy of the same version, if there is one.

A primary that fell behind this way is skipped for 20 seconds, one that failed for 60 seconds. Uploads that complete on a mirror in the meantime do not extend that time.

---

## Failover Reads

When a read from the primary fails, the primary is considered dead for 60 seconds (`primary_dead` on `/api/filesystems`) and reads prefer the mirrors in that window. A read that only gets no answer in time counts as a failure of the store once it happens three times within 30 seconds.

A store that gives no answer is never taken as proof that a file is gone: the client gets an error that says the store does not answer, and the metadata keeps every copy it knows of.

If a message chunk or store becomes unreachable (e.g. FloodWait rate limit or network issue):
- VulquantaFS automatically fails over to available mirror stores or replicas chunk-by-chunk.
- Read operations resume seamlessly at the exact byte where the failure occurred.

---

## Disaster Recovery / Promotion Runbook

If a primary store channel is banned, deleted, or permanently lost, follow this step-by-step promotion runbook to swap a mirror store into the primary role:

### Step 1: Stop VulquantaFS Service
```bash
docker stop vulquantafs  # or sudo systemctl stop vulquantafs
```

### Step 2: Edit `config.yaml`
In `config.yaml`, swap store roles under `filesystems`:

```yaml
# BEFORE
filesystems:
  media:
    primary: tg-main
    mirrors:
      - tg-backup

# AFTER
filesystems:
  media:
    primary: tg-backup
    mirrors: []  # or keep tg-main if temporarily disabled
```

### Step 3: Restart VulquantaFS
```bash
docker start vulquantafs  # or sudo systemctl start vulquantafs
```
*Note: there is no relocation step on boot. When a file's descriptor is read, VulquantaFS re-expresses it relative to the new primary, so files remain readable from `tg-backup` right away; the content copies are made by the backfill in the next step. This requires that `tg-backup` holds a copy of the metadata: with `pinned_message` metadata a mirror whose messages are too small for the metadata blob (a Discord mirror of a Telegram primary) has none, and promotion then needs `github_repo` metadata.*

### Step 4: Execute Backfill Task
Trigger backfill via curl to ensure all version descriptors are updated and copies are promoted:

```bash
curl -X POST http://localhost:1900/api/redundancy/backfill/media
```

Check task progress:
```bash
curl http://localhost:1900/api/tasks
```

### Step 5: Restore Redundancy
Add a fresh backup channel to `mirrors` in `config.yaml` and run backfill once more to re-establish RAID-1 redundancy!
