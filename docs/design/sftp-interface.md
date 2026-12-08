# SFTP interface

## Why

VulquantaFS published its store over exactly one surface: a single uvicorn process
with WebDAV mounted at `/webdav` and the manager REST API at `/api`. That
covers WebDAV-capable clients and nothing else, while SFTP is what a great
many file managers, backup tools and mount helpers reach for first.

The goal was a second access interface of equal standing — same tree, same
accounts, same guarantees — not a reduced side door.

## Where it sits

```
        SFTP client                       WebDAV client
             |                                  |
      asyncssh listener                 uvicorn / FastAPI
   (vulquantafs/app/sftp/server.py)          (vulquantafs/app/__init__.py)
             |                                  |
             +--------------+   +---------------+
                            |   |
                       vulquantafs/core/ops.py  (Ops)
                            |
              FileApi / DirectoryApi / MetaDataApi
                            |
            repositories (+ encryption, + mirroring)
                            |
                        Telegram
```

Both front-ends are thin: they translate a protocol into `Ops` calls. That
is the whole reason the two behave identically — at-rest encryption, mirror
failover, upload task tracking and metadata batching all live below the
fork, so neither interface can drift from the other.

The SFTP layer deliberately does **not** build on the `asgidav` classes.
Those model WebDAV specifically — `copy_to`/`move_to` take destinations
still carrying the `/webdav/<client>` prefix — so reusing them would have
meant either bending SFTP paths into WebDAV shapes or reworking the WebDAV
layer. Going straight to `Ops` costs a little duplication in exchange for
leaving the running interface untouched.

## Layout and accounts

The namespace matches WebDAV exactly: the root is synthetic and lists one
entry per configured client, and `/<client>/<path>` addresses that client's
tree. `split_global_path()` in `vulquantafs/app/utils.py` is shared between the two.

Authentication reuses `vulquantafs.auth.basic.authenticate`, so the same
`vulquantafs.users` block drives both interfaces, including the anonymous
read-only fallback when no users are configured. Write enforcement mirrors
`READONLY_METHODS`: everything that mutates goes through `_require_write()`
and raises `SFTPPermissionDenied` for a readonly user.

Public key authentication is the one thing SFTP adds. It is off unless
`authorized_keys_dir` is configured, and even then the account must exist
in `vulquantafs.users` — the config stays the single source of truth for who may
write.

## The two hard parts

Everything in SFTP maps onto `Ops` cleanly except file I/O, where the
protocol and Telegram want opposite things.

### Reads: random access over a one-shot stream

SFTP reads are `read(handle, offset, size)` at arbitrary offsets, and
clients pipeline several at once. `Ops.download(path, begin, end, name)`
gives an async iterator that only moves forward.

`ReadHandle` keeps one open stream plus the offset it has reached:

* a read continuing where the last one stopped — the overwhelming majority —
  is served straight from the buffer and the stream;
* a backward seek, or a forward jump larger than `SEEK_FORWARD_THRESHOLD`
  (1 MiB), re-opens the stream at the new offset, which is exactly what a
  WebDAV range request does;
* a smaller forward gap is bridged by reading through, because re-opening
  costs a Telegram round trip while the skipped bytes are already in flight.

An `asyncio.Lock` serialises the handle so pipelined reads cannot interleave
into the shared buffer.

One asyncssh-specific wrinkle: before copying, a client may probe the source
handle with `SEEK_DATA`/`SEEK_HOLE` to skip sparse regions. Nothing stored
here is sparse, so `Handle.seek` answers with a single solid data region and
raises `ENXIO` past the end. Without it, transfers from an asyncssh-based
client fail outright — which is exactly what the integration test caught.

Every read is also bounded by the client's patience rather than by the
store. Opening a file first reads its descriptor and checks that the part
messages it lists still exist; with a store gone, that check used to have no
deadline at all and waited out the backend's whole reconnect cycle, so an
SFTP `OPEN` never answered — FileZilla drops a transfer after 20 seconds of
silence — even though a mirror held both the descriptor and the bytes. The
part check now gives a store the circuit breaker has taken away a short
probe, and skips it entirely for a version every part of which a live mirror
also holds. A content read with nowhere to fail over to is bounded the same
way: an unreachable store answers with its error instead of holding the
first byte until the client gives up. Nothing here weakens into a zero-byte
success: a file that cannot be verified is an error, not an empty download.

### Writes: a size that is not known in advance

Telegram uploads need the total size up front (it decides the part layout);
SFTP never sends it. `WriteHandle` therefore streams sequential writes
straight into `Ops.upload_from_stream` with size `-1`: the stores use the
Telegram streamed-upload protocol (`upload.saveBigFilePart` with
`file_total_parts = -1`, the real total only on the last part), so bytes
travel while the client is still writing. The Discord store already takes
an unknown size.

Writes that run ahead of the streamed position -- pipelined clients such
as sshfs or rclone keep many requests in flight -- are staged in a spooled
buffer: in memory up to `upload_buffer_size_mb`, on disk in
`upload_buffer_dir` beyond that. The upload only moves through a staged
region once it is contiguous from the streamed position, so the stores
always see the file in byte order and a gap waits for the write that
belongs there; a gap no write ever covers is zero-filled on close. A
single write may jump at most `max_ahead_gap_mb` (default 1024 MiB) ahead
of the streamed position; beyond that the upload fails. A write that
lands behind bytes already streamed is rejected too, since those bytes
are already on the wire. A dropped connection aborts the upload rather
than committing a truncated file — `exit()` aborts anything still open
rather than closing it.

At startup the server warns when the disk behind `upload_buffer_dir` has
less free space than a single upload may stage there. Every streamed
upload logs its start and its end (path, bytes, duration, MiB/s), and a
failure logs the reason.

SFTP keeps the name of an open upload in memory, not in the file tree.
Other SFTP sessions cannot open the same path for writing until the handle
is closed or aborted. A new file can only enter the tree after the storage
backend accepts its complete stream; an explicit close without writes
creates an empty file. With a GitHub tree as the primary metadata store, CLOSE
confirms a new file after the content backend accepts it and its reference
is committed to the local SQLite upload journal. That holds for a file the
acting store took over while the primary was down just as much as for one
the primary holds: the reference names the store that owns the content, and
waiting for GitHub there was what turned a bulk upload during an outage into
failed transfers -- a file that had landed answered an error, so the client
retried into its own name and asked whether to overwrite it, once per file
that missed the commit deadline. CLOSE does not wait behind a GitHub stats
or tree commit; it only does so when the journal is unavailable, and then a
commit past its deadline is still not a failed write: the name stays in the
tree, readable, while the commit retries in the background. The local file
is immediately readable either way. A background worker batches references
for GitHub, retries with backoff without dropping entries, and queues the
usual mirror sync. Entries not yet confirmed by GitHub are replayed on
restart. Other metadata layouts retain their existing persistence rules.

Mount `VULQUANTAFS_DATA_DIR` on writable persistent storage and keep its
`uploads/` directory when restarting or replacing the server. Until the
primary receives a reference, the instance's data directory may hold its
only copy. Journal payloads use the metadata encryption key when encryption
is enabled. A failed content write or local journal write is still an
upload failure. An interrupted upload does not leave an empty placeholder,
but a disconnect after persistence and before the reply can still leave a
valid destination.

A store that is slow to confirm is waited for, but not longer than the client
will: CLOSE gives the stores 15 seconds and drops the upload past that
instead of committing it. An SFTP client counts only SFTP replies as
activity -- FileZilla tracks its 20-second inactivity timeout from the last
one, and its keepalive option exists for FTP only -- so a confirmation that
lands after the client has given up leaves a file behind a transfer the
client has already queued again, and the retry then finds its own upload in
place and asks the operator whether to overwrite it. Dropping the upload
past the deadline keeps both answers in agreement: no file, and a retry that
is an ordinary upload. The clock is wall clock rather than runnable time,
because the client's timeout runs on a machine that knows nothing of our
freezes.

## Lifecycle

`start_sftp_server()` returns `None` when disabled and otherwise an
`SSHAcceptor` that keeps serving in the background of the same event loop
as uvicorn. `main()` shuts it down in a `finally` around `run_server`. A
failure to start it (port taken, unwritable host key) is logged and leaves
the HTTP interface running — the second interface must never be able to
take down the first.

The host key is generated on first start (ed25519, mode 0600) and lives in
the VulquantaFS data directory, because a key that changes on every restart makes
clients refuse to connect.

## Known limits

All of these are shared with WebDAV and documented in the README:

* uploads need scratch space the size of the file;
* no append and no partial update — every write stores a new version;
* moving between two clients is refused;
* no symlinks and no real permissions; `setstat` accepts and ignores, since
  refusing would abort otherwise fine `rsync` and `sftp put` transfers.

## Tests

`tests/vulquantafs/app/sftp/` covers the pieces in isolation (path translation,
attribute mapping, both handles, the server methods against a mocked
`Client`, and authentication) plus `test_integration.py`, which drives a
real asyncssh client against a listener on an ephemeral port. The
integration layer is worth its weight: it exercises asyncssh's own protocol
handlers and the OPEN/READ/WRITE/CLOSE handle bookkeeping that the unit
tests bypass.
