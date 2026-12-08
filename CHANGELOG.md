# Changelog

All notable changes to vulquantafs are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
While the version is below 1.0.0, a minor release may change behaviour or
configuration defaults; such changes are listed under **Changed** and marked
as breaking where an existing setup needs attention.

Every release is a Git tag `vX.Y.Z` with a matching
[GitHub release](https://github.com/Xyvran/vulquantafs/releases), and the Docker
images `xyvran/vulquantafs` and `xyvran/vulquantafs-fe` carry the tags `X.Y.Z` and `X.Y`
next to the commit tag. Releases up to and including 0.6.1 were tagged after
the fact on the commits that shipped them.

## [Unreleased]

### Added

- Every backend connection can be routed through a proxy of the
  operator's choice. The new top-level `network` block takes one proxy
  url per platform under `network.backends` -- `telegram`, `discord`,
  `github` and `gitlab` -- as `socks5://user:pass@host:1080`,
  `socks5h://host:1080` (the target hostname is resolved at the proxy),
  `socks4://host:1080`, `http://user:pass@host:8080` or
  `https://host:8080`, written as a bare url or as `{url: ...}`. A
  platform without a proxy connects directly; one with a proxy has no
  direct fallback, so its Telegram and Discord channels and its GitHub
  and GitLab metadata repositories all run through the tunnel.
  `network.kill_switch: true` makes the server check the proxy of every
  platform it actually uses while booting and refuse to start when one
  does not answer, so a broken tunnel fails the boot instead of leaking
  traffic around it. The config generator has a Network section for it:
  a protocol dropdown, a "proxy runs on" dropdown and an `ip:port`
  address field per platform, plus the kill switch. A proxy marked as
  running on the host is written as `host.docker.internal` and the
  generated docker run and compose commands carry the matching
  `--add-host=host.docker.internal:host-gateway` (compose:
  `extra_hosts`), so a proxy on the host works without hand-editing the
  command.
- The server prints a startup report before anything else happens: the
  project mark next to the facts of the machine it runs on (host,
  operating system, kernel, architecture, cpu and core count, memory,
  swap, disk usage of the data directory, uptime, python and VulquantaFS
  versions, the commit this build runs -- the images bake it in as
  `VULQUANTAFS_COMMIT` -- and the config path), the outbound route of
  every backend the config uses (scheme, host and port of its proxy, or
  a direct connection) with the public ip each proxy exits from, and the
  loaded config with every secret replaced by `<redacted>` -- api hashes,
  bot and Discord tokens, user passwords, the jwt secret, an inline
  encryption passphrase and the password inside every proxy url, while a
  `passphrase_env` stays readable because it names where the secret
  lives. A console or a bug report therefore starts with the full
  picture and no credentials.
- Simulated outages for the backends, to exercise failover and timeouts
  without touching the network. The manager API gained admin-only
  endpoints -- `GET /api/outage`, `POST /api/outage/{platform}`,
  `DELETE /api/outage/{platform}` and `DELETE /api/outage` -- for
  telegram, discord, github and gitlab, with the modes `silent` (calls
  are held until the outage is lifted, so the caller's own bounds fire
  as they would against a service that answers nothing), `down` (calls
  are refused) and `slow` (calls are delayed by `delay_s`). The outage
  is injected at each platform's RPC entry points, inside the process.
  The `vulquantafs.users` entries gained an `admin` flag (a checkbox in
  the config generator) for these endpoints; the flag travels in the
  bearer token, and a small toggle page for admins is served at
  `/outage`.
- A project logo, now visible across the project: in the README, as the
  favicon, navbar logo, docs hero image and social card of the
  documentation site, and on the web frontend's landing page.
- Git-backed metadata stores (GitHub and GitLab, tree layout) take a new
  `squash_history_max_commits` setting (default `0`, off). Once the
  branch's commit history grows past it, the periodic heal rewrites the
  branch into a single commit that carries its whole current state:
  GitHub gets a genuine parentless orphan commit, GitLab -- whose commits
  API cannot create one -- a commit forced onto the history's oldest
  ancestor that replays the current state. Git backends keep every
  deleted blob alive for as long as a commit references it, so an
  unbounded history grows the repository's storage (and the cost of a
  fresh clone of it) forever; with the squash the old history loses its
  reference and the backend's garbage collection reclaims the blobs. Set
  it on any store, primary or mirror; a single primary metadata store
  alone is enough. A history whose tree walks truncated refuses to
  squash, and a store that cannot be squashed is logged and skipped, so
  the heal worker retries on the next round.
- Metadata pushes are configurable per file system (``metadata_push:
  {mode, window_ms, parallel_stores}``). The default ``mode: coalesced``
  merges the pushes of operations that run within one window (300 ms) into
  a single store write: deleting a folder over SFTP -- the protocol names
  one file at a time, so every removal pushed the whole tree to the
  mirrors -- now pays one mirror sync for the burst instead of one per
  file. The callers of a coalesced push still wait for the write that
  covers them; a push that fails is logged and caught up by the heal
  worker instead of failing operations whose local changes are already
  real. ``mode: inline`` restores the previous behaviour. With
  ``parallel_stores: true`` (the default) the primary and the mirrors are
  written at the same time, so a push lasts for the slowest store instead
  of the sum of all of them.
- The GitLab tree mirrors read the blobs a full-tree sync needs (the
  content GitLab commits alongside its actions) concurrently; the new
  ``blob_fetch_concurrency`` setting (default `8`, like the GitHub
  equivalent) turns a catch-up sync over thousands of blobs from a chain
  of round trips into a handful of parallel ones.

- Every branch gets a preview of the web frontend and the documentation
  on GitHub Pages, next to the Docker preview images: one preview per
  pull request under `/pr-preview/<number>/`, rebuilt on every push and
  removed when the pull request closes, and one per branch without an
  open pull request. Previews deploy through the same GitHub Actions
  mechanism as the production site, so the Pages source stays on
  "GitHub Actions" and no repository setting changes. Each deployment
  carries the previous site over through the `pages-site-state`
  artifact, so publishing or removing one preview leaves the production
  site and the other previews alone; a preview deploy that finds no
  production content in the state rebuilds it from master first. The
  frontend builds with `NEXT_BASE_PATH` and the docs with
  `DOCS_BASE_URL`, which is what puts a preview under its own path.

- The config generator has a **Maximum RAM** field: pick a ceiling and the
  generated `docker run` and `podman run` commands carry it as `--memory`
  with the same amount of swap in `--memory-swap`, and the compose file as
  `mem_limit` and `memswap_limit`. The cap lives on the container, not in
  `config.yaml`, so it holds for everything the server does; leaving it at 0
  keeps the commands free of the flags. Equal memory and swap leaves the
  container no swap to fall back on, so the server frees unused memory
  instead of slowing down; the deployment guide gained a Memory section, and
  sample ceilings are 2048 MB, or at least 1500 MB with several bots.
- A new top-level `memory` block with `memory.max_mb` puts a ceiling on the
  server's own memory use. Past 90% of it the server refuses new uploads and
  new SFTP sessions -- with a message the client can retry -- while the
  transfers that are already running finish; without it a host that runs out
  of memory lost every transfer at once to the OOM killer. A lower container
  limit still wins, so the setting never fights `--memory`: the server pulls
  back before the kernel does. `0` is the default and leaves the ceiling to
  the container. The config generator's Maximum RAM section gained a matching
  field, and the configuration reference documents the block.

### Removed

- The Telegram Mini App. Its pages under `/telegram-mini-app` (the file
  explorer, the manager and Telegram-import clients, the WebDAV client
  they shared and the theme), the `@telegram-apps/sdk` dependency, the
  `GET /api/message/{channel_id}/{message_id}` and `POST /api/import`
  endpoints that existed only for it, its documentation page and every
  mention of it in the README and the docs are gone. The web frontend
  keeps the config generator, the getting-started guide and the landing
  page, whose three cards now link to the generator, the guide and the
  documentation; the Manager API keeps every endpoint that is useful
  outside the mini app.

### Changed

- The `Branch names` workflow runs per branch *and* event. A push and the
  pull request for the same branch shared one concurrency group, so the
  second run cancelled the first -- and a cancelled run is reported as a
  failed check, which turned a green branch red on the pull request.
- The watchdog samples a long stall repeatedly instead of once. A freeze
  can outlast every client timeout -- the FileZilla test logged one of
  nearly two hours during which the server wrote nothing at all -- and the
  single stack dump it produced showed only where the loop was when it
  resumed. The sampler now takes a stack every 30 seconds during a stall,
  up to 20 per stall, and says so when the event-loop thread holds no
  Python frame at all, which is the difference between a blocking call in
  the interpreter and a process that was not scheduled.
- Branches start with `preview/`. Every branch except `master` carries the
  prefix, which marks it as a candidate -- reviewed, built and deployed as a
  preview, never released as-is -- while `master` keeps carrying releases. The
  new `Branch names` workflow fails a branch push or pull request whose name
  breaks the rule and names the expected prefix, `AGENTS.md` at the repository
  root states the same rules for AI agents, and the contribution guide and the
  developer overview describe them next to the branch commands.

### Security

- Credentials no longer reach the log or the startup report. The console
  writer scrubs every line before it is written -- the formatted text, so a
  traceback counts too -- and masks the password in a proxy url
  (`socks5://alice:***@host:1080`), a Telegram bot token wherever it appears
  (including inside an API url) and every literal secret the loaded config
  holds: user passwords, the JWT secret, the Telegram api_hash and bot token,
  the Discord bot tokens, the encryption passphrase (also when it comes from
  its env variable or file), the GitHub and GitLab metadata access tokens and
  the proxy passwords. A failing proxy probe in the startup report used to
  print the library's message with the url -- password and all -- and is
  scrubbed as well.

### Fixed

- The process no longer grows with every uploaded file until the container
  kills it. The FileZilla test ran 7 206 files through SFTP and the server
  was killed just past 7 200, after which every retry was refused for the
  rest of the run: glibc raises its mmap threshold after the first large
  block is freed, so every following 512 KiB upload buffer came out of a
  heap arena and stayed there when it was freed -- about a third of a
  megabyte per file, 895 MiB to 2 GiB over 6 000 uploads. The threshold is
  now pinned at 256 KiB with `mallopt`, below the smallest buffer a
  transfer moves, so freed buffers leave the process at once and the
  ceiling is never reached. The memory keeper also writes one `Memory:`
  line every five minutes with the resident size next to the Python heap
  block count, so a log that ends in a kill shows whether the code leaked
  or the allocator held on, and it trims from a quarter of the ceiling
  instead of half.
- A download no longer fails because the store was away for a moment. The
  read of a file's descriptor used to give up on the first refusal, so a
  transfer that started while the primary store was reconnecting -- a
  Telegram bot session coming back after a ban, a dropped network -- ended
  in an error for a file that was there all along. The read is tried again
  while the failure looks like a store outage: three attempts at most,
  one second apart and inside a four-second budget, each retry bounded by
  the short three-second probe so the client still gets its answer within
  the 20 s it waits. Only when every attempt is spent is the store marked
  down for the rest of the failover, and a failure that is not an outage
  -- a request that cannot be built, a descriptor that is really gone --
  still fails at once.
- A slow store no longer leaves a file behind a transfer the client has
  already retried, which FileZilla reported as "The target file already
  exists" for a file the operator had only uploaded once. An SFTP client
  counts only SFTP replies as activity, so its 20-second inactivity
  timeout ran while the server was still waiting for the store to confirm
  the upload; when the store confirmed a moment later, the client had
  failed the transfer but the file was there, and its automatic retry
  found its own work in place and asked whether to overwrite it. The
  CLOSE now waits 15 seconds at most and drops the upload past that
  instead of committing it, so the two answers agree: the retry is an
  ordinary upload of a file that does not exist yet.
- A refused SFTP session is turned away instead of raising inside
  asyncssh's factory. The 33rd simultaneous connection used to raise
  `ConnectionRefusedError` from `connection_made`, which asyncssh reports
  as an unhandled callback error and which left the transport open: the
  client waited out its own timeout on a connection nobody would ever
  answer, and the socket stayed allocated. The server now answers with an
  SSH disconnect that carries the reason ("at most 32 SFTP sessions may
  run at once, retry when the others finish") and closes the transport, so
  a refused upload fails fast and FileZilla retries it instead of hanging.
- An SSH session that goes silent no longer holds its slot forever. When
  the process is frozen -- suspended with its container, or swapping --
  the client gives up after its own timeout and sends nothing more, so the
  kernel never reports the socket as closed and the session kept counting
  against the cap. After one such freeze the server sat at its cap with 32
  dead sessions and refused every new connection, including the retries
  from the client that had just lost them. Every session now sets an SSH
  keepalive (30 s interval, 4 missed replies), so a dead peer is noticed
  and its slot comes back.
- The log queue is bounded, so a console that stops draining can no longer
  cost memory. The writer thread already kept a slow stdout off the event
  loop, but the queue it fed was unbounded: a stalled console during a
  ten-thousand-file upload buffered every record of it, which on a small
  host means swapping instead of serving. The buffer now holds 20 000
  records and drops what does not fit; the next record that does fit
  reports how many lines went missing, so the loss is visible rather than
  silent.
- A stalled surface no longer surfaces as a burst of unrelated
  timeouts. Bounds that measured wall-clock time -- the general Telegram
  RPC bound, the mirror descriptor confirm, the file-descriptor read
  bound and Discord's live upload-slot wait -- charged a frozen event
  loop against their budget and fired all at once when the loop woke
  again. They now measure only the time the process actually had to run,
  through `vulquantafs.utils.stall`, and the watchdog records a freeze
  that is still in progress, so a bound expiring exactly at the recovery
  sees the frozen time too. The tee supervisor measures its grace
  windows the same way: a primary that was merely frozen with the rest
  of the process is no longer cut the moment the loop resumes, which
  completed the upload on the mirror and sent the replication worker off
  to restore it right when the system was busiest.
- An upload the mirrors already hold no longer dies on a silent primary.
  Under a simulated Telegram outage (the `/outage` page, `mode: silent`)
  every byte still reached the mirror in about a second, yet uploads went
  one after another with FileZilla saying the store did not confirm within
  15 s. The tee supervisor measures the primary's silence in runnable
  time, subtracting every event-loop freeze from the same window, so on a
  loop that keeps stalling the recorded freezes cancel the whole
  5-second grace: the silent primary was never cut and the upload waited
  out the client's CLOSE deadline. Both windows now have a wall-clock
  backstop as well -- 8 seconds once the last byte has gone out to every
  branch, 12 seconds for a full branch mid-stream -- and the first one
  does not wait for the mirror task to return either: a primary that has
  not moved for that long is cut whatever the freeze bookkeeping says, and
  the upload completes on the mirror well inside the deadline. The cut
  marks the primary dead as before, so the retries that follow go straight
  to the mirror instead of each waiting out the deadline again.
- A backend outage no longer escalates into a total stall. Under a
  simulated multi-minute Telegram outage with a client opening one SFTP
  connection per file, the event loop's stalls grew with every retry
  until the process died mid-transfer. Three bounded-concurrency guards
  cut the paths that feed that spiral: the SFTP server refuses a 33rd
  simultaneous session, at most 8 streaming uploads push bytes into the
  stores at once (further handles wait for a slot instead of joining the
  convoy), and at most 128 Telegram RPCs are in flight across all bots.
  They are module constants rather than settings, so the server cannot be
  configured back into the failure mode.
- A full metadata-tree sync (`push_full`) no longer freezes the event
  loop for the length of the walk: the tree diff hands the loop back every
  128 entries, so the SFTP sessions waiting on it keep their turn while a
  large store is compared, and the deterministic per-name path encryption
  stays memoized so repeated full-tree syncs become lookups instead of an
  AES-SIV construction per name. The walk stays on the event loop: it
  reads the live tree that the incremental writes mutate, and moving it to
  a worker thread bought nothing but a thread hop and a lock the callers
  had to reason about.
- When the tee supervisor cut a stalled primary and every mirror had
  failed too, the client saw the cut's "Primary upload cancelled" instead
  of the mirror's own error, and the mirror errors were dropped without a
  trace. The mirror's failure is now what the client gets, and each
  failed mirror is logged before it is raised.
- A backend that hangs while the caller is being bounded no longer holds
  the shutdown: every cleanup step has a bound of its own.
- One Ctrl+C shuts the server down cleanly. The signal is announced, the
  web server's shutdown gets up to 10 seconds for open connections,
  every cleanup step -- replication workers, the metadata heal worker,
  the listing stats and metadata stores, the cache sweeper, the SFTP
  server and every backend session -- announces itself, reports how long
  it took and is bounded at 15 seconds, leftover tasks are cancelled, and
  the run ends with "VulquantaFS shut down successfully in X.Xs.
  Goodbye!" instead of a raw KeyboardInterrupt traceback. A daemon
  heartbeat logs "Still shutting down..." every couple of seconds, so a
  step stuck in a library call does not look like a dead process. A
  Ctrl+C during startup ends with the same goodbye, a second one drops
  the remaining connections immediately, and pressing it twice more
  force-exits as an escape hatch.
- A Telegram hiccup at startup (the 12 simultaneous fresh bot sign-ins of
  the fix-build preview all hit `RPC_CALL_FAIL` and the container exited)
  no longer aborts the whole start. Transient login failures -- Telegram
  internal errors, flood waits, and the `Request was unsuccessful N
  time(s)` Telethon raises after exhausting its own retries -- are
  retried per bot with capped exponential backoff (5 attempts, 5 s base)
  and flood waits honoured up to 30 s; fresh sign-ins are staggered so
  the bots do not hammer Telegram's auth endpoint together. A bot that
  still cannot log in is excluded from startup as before; only a
  permanent error (broken session, bad credentials) aborts the boot.
- The allocator no longer holds memory the kernel could take back. RSS
  climbed while the caches were steady because glibc grows a heap arena
  per allocating thread and keeps freed memory in that arena's free lists
  instead of returning it; a server with dozens of threads then sits on
  the slack of all of them. The arenas are bounded at startup
  (`mallopt(M_ARENA_MAX, 2)` with a lower trim threshold), a keeper task
  calls `malloc_trim` every 30 seconds once the process is above half of
  its ceiling, and tracemalloc switches itself on at four fifths of that
  ceiling -- logging the ten largest live allocations and switching off
  again after ten minutes, so the diagnostic costs nothing in normal
  operation. The ceiling is the container's cgroup limit when there is
  one.
- A tunnel that cannot reach a platform for a moment no longer aborts the
  boot, and a boot that does fail says why in one line instead of dumping
  an `ExceptionGroup`. During a test run the WARP tunnel dropped for about
  thirty seconds: the public-ip probes timed out, then all ten Discord bots
  failed to log in with `aiohttp_socks.ProxyError: Host unreachable` and
  the container exited. The SOCKS5 reply arrives as a `ProxyError`, which
  is neither an `OSError` nor a `TimeoutError`, so the Discord login's own
  retry loop read "the exit node cannot reach Discord right now" as
  permanent and gave up on the first attempt; Telegram's login classifier
  had the same gap. Both now treat a proxy reply as transient through
  `vulquantafs.utils.proxy.is_transient_proxy_failure`, the same
  classification for both socks libraries, while a reply the proxy itself
  rules out -- connection not allowed by ruleset, command or address type
  not supported -- stays permanent, as does an invalid proxy url. The
  login's existing five attempts with backoff ride out a hiccup of that
  length. When the boot does fail, `main.run` now unwraps the task group,
  logs `VulquantaFS could not start: <error>` for each real reason and
  exits non-zero; a Ctrl+C that arrives inside the group still ends with
  the usual goodbye.
- An SFTP close no longer waits for the reference commit indefinitely. A
  GitHub read timeout plus the write thread's inline retries held the
  shared commit batch for over 27 s during the second bulk retest
  (FileZilla disconnects after 20 s of silence), killing uploads the
  server persisted moments later. The close now answers after 15 s at the
  latest; the commit keeps retrying in the background, and a blob whose
  file was retransmitted meanwhile is written under that file's current
  descriptor id.
- A dropped or failed SFTP upload no longer leaves an empty destination
  that makes FileZilla pause the queue with an overwrite prompt. Opening a
  new file claims its path in memory; only close can publish it, and a
  disconnect before an overwrite commits leaves the previous file in place.
- The event-loop watchdog reports when the sampler itself missed its
  schedule, so a frame sampled late is not mistaken for the cause of a stall.
- Use Python's standard `asyncio` loop by default instead of automatically
  enabling uvloop. Set `VULQUANTAFS_EVENT_LOOP=uvloop` to opt back in.
- Starting up now reads only the metadata store that holds the most recent
  tree instead of reading every store. Git stores date their tree with
  their branch head, and that head is two small GETs away -- so the boot
  probes every store's head first and reads only the winner (the primary
  preferred on a tie: exactly what reading and comparing every store used
  to conclude). A store whose probe fails counts as gone for this boot and
  is marked stale for the heal instead of being read, a store that holds
  nothing boots the fresh installation as before, and a store that cannot
  date itself cheaply (a pinned message or a document store) falls back to
  the unconditional read. A rate-limited GitLab mirror could hold the boot
  for a first wave of listing retries before anything was served; now one
  cheap probe either answers or skips the store.
- A git-backed metadata store keeps a local snapshot of its last tree
  listing, keyed to the head it was listed at. A boot that sees the same
  head serves the tree from that snapshot: the listing has not changed, so
  the hundreds of paginated GETs -- and the 429 waits a slow backend adds
  to each of them -- are paid only when the branch actually moved. A
  missing, unreadable or stale snapshot just makes the boot list the tree
  the old way.
- The GitLab facade publishes every 429's prescribed wait to all the
  requests of one project. Requests that each burned their own retry
  budget against the same limiter at the same moment sustained the limit
  through wave after wave of bursts; every send now holds off until the
  longest pause asked for has passed, so a concurrent listing pool that
  hits the limit crawls instead of storming it.
- Starting up no longer waits for the first full metadata write. ``init()``
  loaded the trees of every store one after another and then synchronously
  pushed the winner back into all of them (mirrors that missed something get
  a full sync), so the SFTP server came up only after the slowest store
  finished its catch-up -- measured: a boot of over 15 minutes, most of it a
  GitLab mirror's paginated listing of an 81k-entry tree plus its 429 waits.
  The first push now runs as a background task: the boot has a loaded,
  readable tree, that is all serving reads needs, the heal worker makes the
  same write a moment later, and a failing startup push is logged and caught
  up by the heal instead of holding the server. Shutdown cancels a push that
  is still running.
- The Discord bots of a file system log in concurrently instead of one after
  another (about two seconds of handshake per bot, half a minute for eleven).
  A failed login still closes the bots that did make it in.
- Paginated GitLab listings fetch their pages concurrently: GitLab reports
  the total page count, so the pages beyond the first are requested at once
  (bounded by ``blob_fetch_concurrency``) instead of one round trip -- and
  one 429 wait -- at a time, which alone took a quarter hour of boot for the
  812-page tree listing above.
- A boot no longer crashes when the startup write of the metadata fails
  for every store while a tree could be read from one of them. The
  previous behaviour raised "Writing the metadata failed for every
  store" out of ``init()`` and took the server down, which let one
  store's transient outage (a rate limit, a repository that answered
  slower than the write) stop the whole file system even though its
  metadata was loaded and readable. The failures are now logged, the
  failed stores stay marked stale, and the periodic heal re-syncs them.
  A boot with no readable tree at all still refuses to start.
- The full metadata sync onto a GitHub tree store no longer refuses a
  repository whose recursive tree listing GitHub truncates (over 100,000
  entries or 7 MB -- a size a busy metadata repo passes permanently, so
  refusing meant the store never healed again). The sync now rebuilds
  the listing one directory at a time, the same fallback the loading
  path already used, and only refuses when even a single directory's
  tree comes back truncated.
- The GitLab metadata facade waits out HTTP 429 rate limits instead of
  failing the request: it retries on the wait GitLab prescribes
  (``Retry-After``, capped), or on a doubling backoff when none is
  given, a few times before raising. A full-tree sync fires enough
  requests in a burst to hit the usage quota, and one un-retried 429
  failed the whole store write at boot.
- Directory metadata deletes and moves no longer rewrite the whole
  metadata tree. Deleting a folder over SFTP re-sent every blob it kept
  as tree elements, and moving one re-sent them under a new prefix: on a
  grown metadata repository a single request exceeded GitHub's "your
  input was too large" processing limit (one sync of an 80k-entry store
  answered with it until one landed after 26 minutes), and the whole
  rewrite with it. Both now overwrite their path on top of the branch's
  current tree with an overlay commit that names only the entries on it,
  and a delta larger than one request arrives in chunks of at most 1000
  elements chained by base tree with the branch moved once at the end.
  The full sync commits its diff the same chunked way.
- The GitLab metadata facade re-read the branch's whole recursive tree
  (hundreds of paginated GETs on a grown repository) to diff every
  overlay commit: each file drop, each stats commit, every sync chunk
  paid that again, the rate limits it hit while doing so added 30 s
  waits (measured: a single-file delete alone took 18 minutes), and
  cumulative 429 retries on a big folder delete stretched it into hours.
  The branch's listing is now cached and keyed to its head commit: comes
  free, writes that land through the repository fold their actions back
  in and files-API writes refresh the head once, and a write from
  elsewhere invalidates the cache with one re-read.
- Deleting a file through the protocols no longer leases out its own
  metadata commit per file. SFTP and WebDAV name one removal at a time,
  so a folder with 20k files used to pay two repository API calls per
  file in the coalesced window (one to delete the blob, one to advance
  the ref). The deletions a window collects now land as one overlay
  commit that removes every path at once (flushed when 100 files or 5
  seconds have accumulated); a failed flush is re-queued and caught up
  by the next push, and a missing branch (a store not yet synced) is
  simply dropped from the queue.
- A GitLab metadata mirror that could not do the work (its storage backend
  answering "Deadline Exceeded"/"Stream removed" after the full request
  timeout, or the connection dying) no longer holds every file operation
  up. Every push writes the full metadata tree to the mirrors, so deleting
  a file with a failing GitLab mirror cost its request timeout per removal
  -- measured: minutes per file, days for a folder. The GitLab tree mirror
  is now behind the same circuit breaker as the GitHub ones: transport
  failures and such deadline answers trip it, every further call is
  refused immediately (the store is marked stale and the heal worker
  catches it up later, as before), and a cheap background probe alone
  waits until GitLab answers again. One failing write pays the timeout
  once; after that an escalating probe back-off (twice the cooldown per
  consecutive trip, up to sixteen times) keeps re-tries of a mirror
  whose reads answer but whose writes keep deadlining rare, so a
  permanently broken mirror costs one write timeout per escalating
  interval instead of nearly constantly.
- A full metadata sync onto the GitLab tree mirror now arrives as a
  series of commits of at most 500 actions instead of one commit for the
  whole tree. GitLab applies a commit's actions in a single storage
  operation, and the batches of a tree with thousands of entries exceeded
  that operation's own deadline ("4:Stream removed (Deadline
  Exceeded)") every time, no matter which repository or access token the
  mirror used -- the reason a healthy-looking GitLab mirrored nothing.
  The actions of one sync never name a path twice, so the capped commits
  land cleanly one after the other; a sync that stops in between leaves
  the store stale and the next push re-syncs it, as before.
- The file data of a replicated file system now heals itself the way the
  metadata does. With ``sync: tee`` a mirror write that failed (a mirror
  store being temporarily down, for instance) was detected and the file's
  path was put on the persistent replication queue, but no worker ever
  drained the queue for a ``tee`` file system: the copy only came back
  through a manual backfill. A replication worker now runs for every file
  system with mirrors, whatever its ``sync`` mode, and ``inline`` writes
  report their gaps to the queue as well. A store that was unreachable
  during an upload is caught up automatically once it is back, with the
  queue's usual backoff, without manual action.

- The primary metadata store is no longer the source of truth by
  definition. It always was, so a mirror that kept receiving writes
  while the primary was down (as reported in the logs: metadata was
  still written to the mirror) lost those writes at the next boot to
  the primary's older copy -- which was then also synced over the
  mirror, erasing them there too. Every store is now read at start and
  dated: git stores by the branch head commit's date, document and
  pinned-message stores by a revision that every push writes into the
  metadata document. The most recent tree is served and the older
  stores are re-synced to it, primary included. Within a short window
  (~1 minute) the primary keeps the lead, so the blink between two
  stores' write clocks never flips the source of truth in calm
  operation.

- The metadata store constructors no longer touch the network. The
  GitHub stores resolved their repository with a blocking call in
  `__init__`, on the event loop, while the configuration loaded: with
  api.github.com unreachable, PyGithub's retry cycle froze the whole
  server before the replicated metadata layer even existed, and a
  perfectly healthy GitLab mirror never got the chance to serve. The
  repositories now resolve lazily on the first API call, which runs on a
  worker thread; a failure there surfaces as that store's read error, so
  the layer fails over to the next store and the heal worker catches the
  unavailable store up once it answers again. The GitHub metadata
  clients also cap PyGithub's retry cycle at two attempts, and a circuit
  breaker refuses the store's calls once one of them ran into a dead
  connection, while a background probe alone waits for the service: one
  outage costs its connection timeouts once -- at boot, instead of
  several minutes -- and then no listing, write, stats commit or heal
  queues behind it again. When the probe finds the service answering
  again, the breaker closes and the heal worker brings the store back in
  line within a probe interval.
- The full metadata tree sync and the GitLab tree mirror no longer send
  a create element that carries both a sha and a content: the GitHub
  Git tree API rejects that combination with a 422, which left every
  sync with new blobs failing forever, and the GitLab mirror dropped
  the deletion of a stats file through a blob fetch of a null sha.
- The Docker image names in the config generator's command panel and in
  the getting-started guide follow the repository the site is built from.
  They were hard-coded (and kept pointing at a foreign namespace, because
  `scripts/sync_badges.py` only knew how to replace the upstream's names).
  `next.config.ts` now derives the Docker Hub image, the GHCR image and the
  Pages URL from `GITHUB_REPOSITORY` and `DOCKERHUB_NAMESPACE` at build
  time, and the Pages workflow and the `vulquantafs-fe` image build pass them
  in. The GHCR image is shown as `ghcr.io/<owner>/<repo>/vulquantafs`, the path
  the workflows actually publish to.

### Changed

- `scripts/sync_badges.py` and the "Sync README badges" workflow only
  touch `README.md` now; the web frontend sources are no longer rewritten.

### Added

- Repository metadata stores (GitHub and GitLab) now have a `layout`
  option. `tree` (the default for both) mirrors the directory tree into
  the repository's own directory structure, one blob per directory,
  written incrementally -- the shape `github_repo` has always used.
  `document` keeps the whole tree in one JSON file that is rewritten on
  every push, the same shape the pinned-message store uses, and is
  AES-GCM encrypted when at-rest encryption is on. GitLab's tree layout
  speaks the same engine as the GitHub store (incremental writes, diff
  sync, per-folder stats files, directory dates) through a REST facade,
  so both hosts behave identically; a GitLab repository that still holds
  the single-document layout of an older release is migrated to the tree
  layout automatically on the first push. The config generator offers
  the layout for both hosts and reads it back from an existing config.
- The config generator also gained the `file_path` option for GitHub's
  document layout, matching the GitLab store. The file path is only shown
  (and written) for the document layout, where it means something. The
  generator now checks the metadata stores of a file system the way the
  loader does -- two pinned-message stores on one store, the same
  repository twice, a pinned store outside the file system, a missing
  repository or access token -- and shows the problem inline; the store
  picker of a pinned-message store only offers the file system's own
  stores, and renaming a store keeps the pinned-message stores pointing
  at it.
- The Docker images are published to GHCR (`ghcr.io/<owner>/vulquantafs` and
  `ghcr.io/<owner>/vulquantafs-fe`) next to Docker Hub, with the same `latest`,
  commit, `preview` and release tags. GHCR publishing uses the workflow's
  own `GITHUB_TOKEN`, so a fork without Docker Hub secrets still ships its
  images; Docker Hub publishing is skipped with a warning there instead of
  failing the workflow.
- Config generator: the Docker command panel has a registry switch, so the
  shown `docker run` command and `docker-compose.yml` pull the image from
  Docker Hub or from GHCR.
- The web frontend's home page links to the documentation next to the
  getting-started guide. The link is relative, so it follows the fork's own
  Pages site like the other buttons on the page.
- Config generator: the Docker command panel has an engine switch, so the
  shown commands and hints use `podman` and `podman-compose` instead of
  Docker when Podman is selected. Docker stays the default.
- This changelog, SemVer release tags and GitHub releases. A pushed tag
  `vX.Y.Z` publishes the release notes from this file and adds the version
  tags to the Docker images of that commit.
- New config block `vulquantafs.listing` for folders with many files (see
  "Large folders" in the README). `validate_on_list` (default `true`) can
  turn off the check of every file's content messages during a listing,
  which halves the store reads of a WebDAV `PROPFIND` or an SFTP `ls`.
  `message_cache_size` (default `1024`) sets how many messages are kept in
  memory per channel; it used to be fixed at 1024, so a folder with more
  files was read from the store again on every listing.
- `vulquantafs.listing.stat_in_metadata` (default `false`) keeps each file's
  size and dates in the metadata, so a listing reads no descriptor at all
  and a folder of 10,000 files opens without 20,000 store reads. Missing
  values are read on the first listing and written back in the
  background, also when the client gives up on the listing halfway. With
  `pinned_message` they are a `stat` field in `metadata.json`, with
  `github_repo` one `.vulquantafsstats.json` per folder. Only turn it on when
  every instance that writes to the file system supports it.
- Config generator: a "Large Folders" section for the `listing` block; it
  is written only with the values that differ from the defaults, and
  "Load Existing config.yaml" reads it back.
- New option `metadata.github_repo.tree_fetch_concurrency` (default `8`):
  when the metadata repository is too big for one recursive tree call and
  the startup falls back to reading it one directory at a time, the
  directories are now read in parallel instead of one round trip after
  another, and the load logs how many directories it read and how long
  the fallback took.
- Redundant metadata (RAID-1 for the metadata, like the file stores have
  for the file bytes). A file system can list extra metadata stores under
  `metadata_mirrors`: any combination of a pinned message in a specific
  store's channel (`store: <name>` -- a Telegram pinned message and a
  Discord pinned message are two separate, individually configurable
  stores), a `github_repo` and a new `gitlab_repo` type. Every metadata
  write goes to the primary store and to each mirror; a store that is
  temporarily unreachable is skipped and marked stale, writes and reads
  continue with the stores that are up, and a background task (every 30 s,
  plus once right after start) re-writes the stale stores until they take
  the tree again. On a restart the tree is loaded from the first store
  that answers, preferring the primary, so a store that was down still
  serves its last consistent copy. `gitlab_repo` keeps the whole tree as
  one document (`metadata.json` by default, AES-256-GCM encrypted when
  at-rest encryption is on) in a GitLab repository -- gitlab.com or a
  self-hosted instance via `base_url`. Without `metadata_mirrors` nothing
  changes: the classic single-store behaviour (including the pinned
  copies a pinned-message metadata store keeps in the mirror channels)
  is preserved. The manager API reports the stores that still await
  healing.

### Changed

- SFTP uploads stream into Telegram and Discord as the data arrives instead
  of being buffered whole first. SFTP does not announce the file size up
  front, so the Telegram store now uses the streamed-upload protocol
  (`upload.saveBigFilePart` with `file_total_parts = -1` per part, the real
  total only on the last part), and large files are sent as ≤ 2 GB document
  parts by the bot without needing a premium account. Writes that run ahead
  of the upload are staged in a spooled buffer: in memory up to
  `upload_buffer_size_mb`, on disk in `upload_buffer_dir` beyond that, so
  strongly interleaved clients (sshfs, rclone with many requests in
  flight) work whatever order their writes arrive in. The upload only
  moves through a staged region once it is contiguous, and a gap no write
  ever covers is zero-filled on close. A write that lands behind bytes
  already streamed fails the upload rather than store a corrupted file,
  and a jump further ahead than the new `sftp.max_ahead_gap_mb` (default
  1024 MiB) is rejected. The disk staging is enforced against the actual
  free space of `upload_buffer_dir`, re-checked on every staged write: an
  upload that would outgrow the disk fails with a clear error ("not enough
  space in upload_buffer_dir: need X, have Y") and is discarded instead of
  being committed truncated, and the startup warning reports the effective
  cap rather than only the configured maximum.

- WebDAV listings report a file's creation date as the date of its oldest
  version. It used to be the time of the listing.

- Cache evictions are logged as one line per run, `Cache: evicted N entries
  (size) to make room` or `… for the disk headroom`, instead of one line per
  entry; the per-entry lines are at debug level.

### Fixed

- A file deleted or renamed while its deferred file-reference create was
  still retrying could reappear after a restart: the retry re-created the
  blob the delete had just removed. All file-reference blob writes of a
  repo are serialised now, and a deferred create that finds its reference
  gone from the tree stops instead of writing. A 422 answer after an
  earlier attempt (whose response was lost) is also accepted as "the blob
  landed" without matching GitHub's message text.
- An SFTP upload no longer fails with "Connection timed out after 20
  seconds of inactivity" when GitHub is slow or briefly unavailable. The
  file reference that reserves the name at open was written to the GitHub
  metadata repo synchronously: a GitHub hiccup (a run of 500 errors) kept
  the open -- and with it the whole transfer -- waiting for over 20 s, and
  FileZilla gave up. The reservation is still made right away, but the
  blob write now runs in the background and retries for about ten minutes
  before the reference is given up on; the upload itself only talks to
  Telegram and Discord.
- A background file reference write whose HTTP response got lost no longer
  drops the file from the live listing: GitHub's 422 "sha wasn't supplied"
  answer means the blob already landed, and is now accepted as success on
  every retry instead of only within one attempt.
- With `sync: tee`, streamed uploads of unknown size (SFTP) now feed the
  re-uploading mirrors from the stream too. The tee refused a stream
  without a size, so with a Discord mirror nothing at all arrived there
  until a later background pass; the branches now end at the stream's
  own EOF instead of at a byte count.
- An upload that fails or is cut off (client timeout, reset connection) no
  longer leaves the empty file behind that the PUT creates first. FileZilla
  listed it as an existing 0 B file and asked "Target file already exists" on
  every retry.
- Uploaded files lost their stored size and dates again right after the
  upload: WebDAV clients such as FileZilla set the modification time with a
  PROPPATCH after every PUT, and that dropped the stat that had just been
  recorded. The first listing of the folder then read the descriptor of every
  file (thousands of store reads, a client timeout). A changed file now gets
  its new stat straight away, and without forcing an extra stats commit.
- A dropped connection to GitHub while creating a file reference (for
  example "Max retries exceeded") is tried again twice before the upload
  fails, instead of ending the upload with a server error.
- Writing the stats of a big folder no longer starves the uploads into it.
  With stats kept per upload the folder's stats (one blob of megabytes for
  10k files) were committed every ~11 s on the same GitHub writer as the file
  references: a commit took 6-10 s, so uploads slowed from 2 s to 4-19 s per
  file and FileZilla gave up after 20 s with "Connection timed out after 20
  seconds of inactivity" (11051 files in, at 02:45). Each failed transfer
  then listed the folder again and the pile of PROPFINDs took the server
  down. After a stats write the next waits ten times as long as it took, and
  a listing reads at most 16 missing descriptors at once instead of
  thousands.
- A stat kept at upload no longer depends on the descriptor reading back as
  complete (it was just written), and when one is skipped the first ones are
  logged as "Did not keep the stat of ... on upload".
- Listing a folder of freshly uploaded files no longer reads every file back
  from the store. An upload did not keep the file's size and dates, so the
  first PROPFIND of a 20k-file folder read 20k descriptors and 20k encryption
  headers from Telegram (flood waits, about 45 minutes) and FileZilla gave up
  after 20 seconds with "Failed to retrieve directory listing", every time.
  The stat is now recorded when the file is written, the encryption header is
  kept from the write, and both go into the stored stats like any other.
  Folders uploaded by an earlier version are read once, as before.
- A metadata repository too big for GitHub's recursive tree (100,000 entries
  or 7 MB) is read one directory at a time with the tree API. It fell back to
  the contents API, which stops at 1000 entries per directory, so a folder of
  20k files came back with 1000 of them after a restart.
- Bulk uploads with a `github_repo` metadata store no longer freeze the whole
  server. Every new file is one commit in the metadata repository, and
  PyGithub made that call on the event loop. When GitHub throttled the
  commits, the loop sat in PyGithub's rate-limit sleep for minutes: no
  request was answered, the Discord heartbeat blocked, and FileZilla failed
  files with "Connection timed out after 20 seconds of inactivity" (11 files
  of a 20k-file test). Creating, deleting and moving file references now run
  on a dedicated GitHub writer thread. It is a single thread because all
  writes are commits on one branch, so the stats commit also stops losing
  races against file commits ("Update is not a fast forward").
- Uploads above 2 GB over WebDAV no longer time out between Telegram parts.
  A streamed file goes to Telegram in parts of up to 2000 MiB, and after
  each part Telegram can take a minute or more to turn it into a message.
  Nothing was read from the client in that time, so FileZilla gave up after
  20 seconds ("Connection timed out after 20 seconds of inactivity") and the
  file stayed at 0 bytes. The next part is now read while the previous one
  is being sent.
- An upload that the client aborts is now logged as a warning
  (`Client disconnected during PUT …`) instead of at debug level, so a file
  left behind incomplete shows up in the server log.
- A large upload into a cache full of small entries no longer freezes the
  server. Making room for it rewrote the cache index after every evicted
  entry on the event loop; with about 10,000 cached files that held every
  request for several minutes, so WebDAV clients timed out ("Connection timed
  out after 20 seconds of inactivity"), directory listings failed and the
  Telegram and Discord connections dropped. Evictions now run in one pass and
  write the index once; the background sweep and bulk removals do the same.
- Large files mirrored to Discord can be written with a Telegram primary.
  The file descriptor lists every Discord part (10 MB each), so a 10 GB file
  needs over a thousand ids and no longer fit Telegram's 4096-character
  message: the upload finished in both stores, then failed with
  `MessageTooLongError`, the client got a 500 and the file stayed at 0 bytes.
  Such descriptors now go into a small `overflow.json` document that the
  descriptor message points at; the message keeps its id. Older versions
  cannot read these descriptors.
- Files whose descriptor went into an `overflow.json` document no longer
  show up with 0 bytes after a restart. The document was read "to the end"
  (`-1`), which only the block cache understood; with `chunk_cache_mb: 0`
  (the default) the download was refused as an invalid range, the
  descriptor counted as lost and the file as empty. Nothing was lost: the
  files read correctly again with this fix.
- With `sync: tee` an upload is no longer written to the local cache as
  well, as the README already promised: the mirrors take the bytes from the
  upload stream, so the staged copy was never read and only cost disk space
  and evictions. `stage_uploads` now only applies to `sync: inline` and
  `sync: background`.
- The `xyvran/vulquantafs-fe` image is published again. Its static build ran
  under arm64 emulation and hit the six-hour job limit; it now runs once on
  the build host, and only the nginx stage is built per platform.

### Security

- With `encrypt_names: true` and `github_repo` metadata, the commit messages
  in the metadata repository no longer contain plaintext file and directory
  names ("Create file reference for movie.mp4"); they name the encrypted
  segment that the path already shows. Commits made by earlier versions keep
  their plaintext messages until the repository history is rewritten or the
  repository is replaced.

### Changed

- The repository is renamed from `VulcanoSoftware/tgdcfs` to
  `VulcanoSoftware/VulquantaFS`. Nothing on disk changes for an existing
  setup: the `tgdcfs:` / `tgfs:` config block, the `TGDCFSMETAV1_` metadata
  blobs and the `TGDCFS_OVERFLOW` caption prefixes written by earlier
  releases are still read, so a data set created under the old name keeps
  opening and is upgraded in place. GitHub redirects the old repository and
  clone URLs, but it does not redirect GitHub Pages project sites, so the
  documentation and config generator move to
  `https://vulcanosoftware.github.io/VulquantaFS/` and the old
  `/tgdcfs/` address returns 404 -- update bookmarks. The GHCR image path
  follows the repository name and is now
  `ghcr.io/vulcanosoftware/vulquantafs/vulquantafs`; the Docker Hub image
  `vulcanosoftware/vulquantafs` is unchanged.

## [0.6.1] - 2026-10-04

### Changed

- When the local cache refuses an entry, the log now says why: which limit is
  hit (`max_size_mb`, `max_files` or the `min_free_mb` disk headroom) with the
  figures, and what holds the rest (pinned entries, entries being written, or
  a disk filled by something outside the cache). The messages read
  `Cache: not caching …`, `… is only partly cached: …` and
  `… is read without the cache: …`.

### Fixed

- A client that hangs up while its request body is being read is no longer
  logged as "Exception in ASGI application" with a traceback; it is logged at
  debug level only.

## [0.6.0] - 2026-09-28

### Added

- `sync: tee` for file systems with mirrors that re-upload (Discord on either
  side, another backend, or `mode: reupload`). The client's upload stream is
  split: the primary consumes it as before and each such mirror uploads the
  same bytes at the same time, without reading them back from the primary and
  without touching the disk. A write lasts as long as the slowest store. A
  mirror that fails mid-stream is detached and backfilled later; a failing
  primary aborts the mirrors. Mirrors that copy server-side are still
  forwarded afterwards.
- `vulquantafs.transfer.tee_buffer_mb` (default `64`): buffer per mirror in tee
  mode.
- Config generator: "Tee" in the Sync select, a "Tee Buffer per Mirror (MB)"
  field, and an on/off switch for the Telegram section like the Discord one,
  so a Discord-only config can be built from the form.

### Changed

- `sync: tee` is refused together with `strict: true` or `write_ack: cache`.
- Discord uploads read a part only once an upload slot is free, so a source
  faster than Discord is held back instead of being buffered whole in memory.
- `backends.discord.max_concurrent_uploads` now defaults to one part per bot,
  at least 3, so every configured bot stays busy.

## [0.5.1] - 2026-09-27

### Fixed

- Discord stores with several bot tokens: editing a message (the mirrored
  file descriptor) went to the next bot of the round-robin and failed with
  403 / error 50005 almost every time, leaving stale descriptor copies in
  Discord mirrors. Edits now go to the bot that sent the message; a message
  whose sender is no longer configured is replaced by a fresh one.
- Listing a folder with thousands of files blocked the event loop for 10 to
  27 seconds per PROPFIND (and made Discord bots miss their heartbeats). File
  lookups by name in a folder are now constant-time.

## [0.5.0] - 2026-09-26

### Added

- Config generator: "Load Existing config.yaml" reads a config back into the
  form, both the current layout and the tgfs layout, and lists keys the form
  has no field for instead of dropping them silently.
- Config generator: a Docker panel with the `docker run` command and a
  downloadable `docker-compose.yml` for the config at hand (ports, data
  volume, passphrase variable from a `.env` file).
- Config generator: a read-only checkbox for users.

### Changed

- Read cache: large files are now cached block by block as they are read.
  Previously a version had to pass `max_file_size_mb`, fit the whole budget
  and leave the disk headroom before a single block was cached, so large
  files were never cached at all. `max_file_size_mb` now limits only what is
  staged whole (uploads and mirror downloads).

## [0.4.1] - 2026-09-26

### Fixed

- A PROPFIND on encrypted files left one empty read-cache entry per listed
  file. They cost no budget, but piled up without a `max_files` limit, could
  evict real content, and their sparse files made a plain `tar` of the data
  directory as large as every file listed.
- `MKCOL` and `PUT` directly below the WebDAV root (outside every configured
  file system) failed with 500. They now answer 403, and a `PUT` whose parent
  folder does not exist answers 409, as RFC 4918 requires. Upload tools such
  as rclone and tgsaver now get a proper answer.

## [0.4.0] - 2026-09-26

### Added

- Local cache on the data volume (`vulquantafs.cache`, off by default). It holds
  ciphertext only and never fails a transfer: a disk error or a full cache
  means the transfer runs without it.
  - Staged uploads (`stage_uploads`): mirrors that re-upload read the bytes
    from the cache instead of downloading them from the primary again.
  - Read cache (`keep_for_reads`): repeated reads are served from disk, filled
    block by block (`block_kb`).
  - Budget and limits: `max_size_mb` (default 20480) is a hard ceiling,
    `max_files`, `max_file_size_mb`, and `min_free_mb` (default 1024) keeps
    free disk space for everything else in the data directory.
  - A background sweep every 15 minutes and at start removes orphans, releases
    stale pins, drops entries unread for `max_age_hours` (default 0, off) and
    evicts down to `target_fill_percent` (default 90) of the budget.
- Write-back uploads per file system (`write_ack: cache`, default `primary`):
  a PUT is answered once the bytes are in the local cache, and a worker
  distributes them to the primary and every mirror in parallel. Requires
  `cache.enabled`, refused with `strict: true`. Until the primary has the
  file, it exists only on the local disk.
- Multi-source downloads per file system (`read_parallel`, default off;
  `read_sources` to limit the stores): a download is split into pieces served
  by every store that holds a complete copy, with per-piece failover.
- `vulquantafs.transfer.upload_parts_in_flight` (default 1): upload several
  Telegram parts at once from a seekable source such as the cache.
- `vulquantafs.transfer.read_parallel_window`: reorder window for multi-source
  reads.
- Manager API: `GET /api/cache` (budget, entries, hits and misses, free disk
  space, last sweep) and `POST /api/cache/evict`. The mini app shows the cache
  in the "Mirrors and replication" dialog.
- Config generator: a "Local Cache" section and the per-file-system fields
  `write_ack`, `read_parallel` and `read_sources`. Only values that differ
  from the defaults are written.

## [0.3.0] - 2026-09-26

### Added

- WebDAV `PROPPATCH`: `getlastmodified` and `Win32LastModifiedTime` set the
  modification time of the latest file version. The Windows attributes
  CarotDAV sends along (`Win32CreationTime`, `Win32LastAccessTime`,
  `Win32FileAttributes`) are accepted and ignored, so CarotDAV no longer
  reports a failed upload. Other properties are refused with 403.
- A startup warning when an explicit `sync: inline` or `strict: true` makes
  every write wait for a mirror that re-uploads.

### Changed

- **Breaking for configs without `sync`:** a file system that leaves out
  `sync` now gets `background` when a mirror re-uploads (another backend,
  Discord on either side, `mode: reupload`) and `inline` for Telegram to
  Telegram forwarding. Before, it was always `inline`, which made large
  uploads with a Discord mirror time out.
- The config generator writes `sync` only when it differs from that derived
  default, and `strict` only when true.
- GitHub metadata loads with a fixed number of API calls regardless of the
  folder count (one recursive tree call, folder dates cached on disk as
  `dir-timestamps-<repo>-<branch>.json`). Startup went from minutes to
  seconds on large trees.

### Fixed

- The Discord login is retried on server errors (5xx, refused connections)
  instead of taking the server down at startup; a rejected token still fails
  at once.
- A request for a path outside every file system (e.g. a browser's
  `/webdav/favicon.ico`) answers 404 instead of raising a `KeyError`.
- WebDAV reported the boot time as the modification date of every folder that
  contains files; the folder dates from the repository history are kept now.

## [0.2.0] - 2026-09-25

### Added

- Discord as a storage backend (`backends.discord`): a Discord channel can be
  a primary or a mirror store. Files are cut into parts of
  `max_file_size_bytes` (default 10 MB), several bot tokens are used in
  parallel, long descriptors travel as attachments, and transient failures
  are retried. Adapted from [dcfs](https://github.com/VulcanoSoftware/dcfs).
- Store abstraction and a new config layout: `backends`, named `stores` and
  `filesystems` with a `primary` and optional `mirrors`. Swapping primary and
  mirror is a config change. The tgfs layout (`private_file_channel`,
  `metadata` per channel, `redundancy`) is still read and translated on load.
- Cross-backend mirroring with replicas in the mirror's own part layout, and
  reads that fail over part by part across copies and replicas
  (`read_preference` sets the order).
- Background replication (`sync: background`) with a persistent queue
  (`replication_queue.json` in the data directory) and retries.
- Manager API: `GET /stores`, `GET /filesystems`, `GET /replication/queue`,
  `POST /replication/retry`.
- Frontend: the config generator edits stores and file systems and has an
  optional Discord section; the getting-started guide covers the Discord bot;
  the mini app has a "Mirrors and replication" dialog.

## [0.1.0] - 2026-09-24

### Added

- vulquantafs, bootstrapped from [tgfs](https://github.com/Xyvran/tgfs) at commit
  `7464666`: Telegram as storage with WebDAV and SFTP access, at-rest
  encryption and GitHub or Telegram metadata.
- Docker images `xyvran/vulquantafs` and `xyvran/vulquantafs-fe`; container user and
  data directory `/home/vulquantafs/.vulquantafs`.

### Changed

- Renamed from tgfs: package `vulquantafs`, environment variables `VULQUANTAFS_*` and
  data directory `~/.vulquantafs`. The old `TGFS_*` variables and a top-level
  `tgfs:` config block still work with a deprecation warning.
- Files and metadata written by tgfs are read unchanged; the on-disk
  encryption format keeps its tgfs constants.

[Unreleased]: https://github.com/Xyvran/vulquantafs/compare/v0.6.1...HEAD
[0.6.1]: https://github.com/Xyvran/vulquantafs/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/Xyvran/vulquantafs/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/Xyvran/vulquantafs/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/Xyvran/vulquantafs/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/Xyvran/vulquantafs/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/Xyvran/vulquantafs/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/Xyvran/vulquantafs/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Xyvran/vulquantafs/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Xyvran/vulquantafs/releases/tag/v0.1.0
