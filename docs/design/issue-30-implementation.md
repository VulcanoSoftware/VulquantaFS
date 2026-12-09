# Issue #30 implementation notes

Design decisions, coverage and known limitations for the major-improvement
bundle (proxies, memory budget, graceful shutdown, startup banner, outage
simulation, Pages previews, Mini App removal). User-facing configuration is
documented in the [configuration reference](../technical-users/configuration.md)
and the [management API](../technical-users/management-api.md); this note is
for maintainers.

## Architecture

Everything additive lives in small, single-purpose modules so the existing
loader (`vulquantafs/config.py`, ~70 KB of battle-tested dataclasses) and the
existing request paths stay untouched:

| Module | Role |
|---|---|
| `vulquantafs/netproxy.py` | Proxy URL parsing/validation, tunnel handshakes (SOCKS5/4, HTTP CONNECT, incl. auth), adapters for Telethon/Pyrogram/aiohttp/requests/PyGithub, credential-free logging (`redacted_url`). Stdlib-only at import time. |
| `vulquantafs/config_ext.py` | Parses the additive YAML blocks (`network:`, `vulquantafs.memory:`, per-user `admin:`) from the same config file; strict bool/int validation; the single central `redact_config`. |
| `vulquantafs/memlimit.py` | Soft RSS budget (`MemoryBudget`): readings, over-limit checks, `allow_new_heavy_operation()` deferral signal. Never raises, never exits. |
| `vulquantafs/startup.py` | Fastfetch-style plain-text banner (system/software/app/network + redacted effective config). No network calls. |
| `vulquantafs/outage.py` | Simulated-status store with JSON persistence + incident history, plus the self-contained admin HTML page. Framework-free. |

Wiring points are deliberately thin:

- `main.py` loads the ext config first (malformed additive blocks abort
  startup before any login), prints the banner, verifies in-use service
  proxies (`verify_network`, kill-switch refusal via `SystemExit`), starts
  the memory watchdog, and shuts down through narrated, time-bounded steps
  (`_shutdown_step`, 15 s each) with a second-signal force-exit hatch.
  Exit codes stay honest: clean signal → 0, real startup errors propagate.
- Backends receive `proxy_url` from their factories (Telegram impls,
  Discord client/factory) or load it at construction (GitHub/GitLab
  document stores). No backend ever falls back to a direct connection
  when a proxy is configured — clients are *constructed* with the proxy.
- The manager app mounts `/memory`, `/outage`, `/outage/history`,
  `PUT /outage/{service}` and `/outage/page` under the existing `/api`
  mount and auth middleware. Admin authorization re-verifies the
  `Authorization` header against the app's injected config and requires
  `X-Requested-With` (CSRF). Simulations are pure state — they cannot
  affect real connectivity by construction.

## Decisions worth knowing

- **Additive config, not schema churn.** `config.py` ignores unknown keys,
  so the new blocks parse in `config_ext` without touching the main
  loader. Old configs load byte-for-byte identically; new keys are
  validated strictly (real booleans only — `"false"` must never become
  truthy; `max_mb` must be a positive `int`, `bool` rejected).
- **Kill switch = startup refusal + no-fallback construction.** The check
  performs a full handshake (greeting, auth subnegotiation, CONNECT)
  because a bare TCP connect proves nothing about credentials. Without
  the kill switch a dead proxy still cannot bypass: operations on that
  service simply fail (loudly) until it returns.
- **`https` proxies are GitHub/GitLab-only.** python-socks and
  aiohttp-socks cannot open TLS *to the proxy*; `requests` can. Validated
  per service at parse time with the service named, instead of failing
  cryptically at first connect.
- **Environment precedence.** With a proxy configured, the
  GitHub/GitLab `requests` sessions set `trust_env=False` so
  `HTTP(S)_PROXY`/`NO_PROXY` cannot override (or punch holes in) the
  configured route. Without a configured proxy, sessions are untouched
  (environment honoured as before — backwards compatible).
- **Soft memory budget.** `max_mb` is an application budget, not an OS
  limit. Crossing it defers *new* heavyweight work
  (`allow_new_heavy_operation()`), logs via the watchdog, and surfaces in
  `GET /api/memory`; running work always finishes on its existing bounded
  buffers. The process is never killed for exceeding it.
- **Redaction is centralized.** `redact_config` decides by key name
  (`token` deliberately matches the singular bot token too — a real past
  leak) and strips proxy userinfo. The banner, logs and generator
  redaction (TS mirror) all funnel through equivalent rules.
- **Previews overlay `gh-pages`.** `pages-preview.yml` builds the
  frontend with `NEXT_BASE_PATH=/<repo>/pr-preview/<n>` and docs with
  `DOCS_BASE_URL=.../docs/`, then commits only that directory onto the
  live `gh-pages` branch. Production workflow files are untouched;
  closing a PR removes exactly its preview directory. Fork PRs are
  skipped (no write access). The PR comment is upserted by marker.

## Known limitations (follow-ups)

1. **Tree-layout metadata proxies.** The GitHub/GitLab *document* stores
   honour their service proxy; the tree layouts
   (`github_repo/__init__.py`, `gitlab_tree.py`) do not apply it yet —
   their traffic follows the environment as before. The startup tunnel
   check still verifies the proxy. Prefer `layout: document` when
   proxying Git metadata traffic is load-bearing. (The tree files are
   58–65 KB; wiring them needs a careful, separately reviewed change.)
2. **Config-generator page wiring.** Types, redaction, the `NetworkField`
   component, `network-yaml.ts` builders and the `UserField` admin
   checkbox are in place; the 86 KB monolithic `page.tsx` still needs
   its Network/Memory/Admin sections mounted and its YAML builder routed
   through `network-yaml.ts`. Until then, hand-written `network:` /
   `memory:` / `admin:` blocks (documented) are the way to use the
   features. Generator output remains backwards compatible either way.
3. **Optional proxy packages.** `python-socks` (Telegram) and
   `aiohttp-socks` (Discord/GitLab-aiohttp) are lazy imports with named
   install hints, not hard dependencies — adding them to
   `pyproject.toml` requires regenerating `poetry.lock`, which should
   land together with the dependency bump.
4. **Memory deferral hooks.** The budget signal exists
   (`allow_new_heavy_operation`, watchdog logging, `/api/memory`); the
   SFTP/WebDAV hot paths do not consult it yet — transfers already stream
   through bounded buffers, so the visible behaviour today is
   observability plus the contract for future gating.
5. **Not tested here:** real Telegram/Discord/GitHub/GitLab traffic,
   real third-party proxies, Docker/systemd shutdown drills, and the
   preview workflow's first live run (it dogfoods on this PR's branch).
   Handshake logic is unit-tested against local SOCKS5/HTTP servers;
   outage/auth, redaction, parsing and budget logic are unit-tested
   without network or credentials.

## Testing

- `tests/vulquantafs/test_netproxy.py` — parsing/validation/adapters plus
  real SOCKS5 (no-auth, auth, wrong credentials, auth-required) and HTTP
  CONNECT (200/407) handshakes against local servers; unreachable proxy.
- `tests/vulquantafs/config/test_config_ext.py` — strict parsing
  (kill-switch defaults/overrides, memory/admin validation, legacy block
  names) and central redaction.
- `tests/vulquantafs/app/test_outage.py` + outage/memory cases in
  `manager/test_manager_app.py` — independence, persistence, history,
  admin/CSRF/unauthenticated matrix, Mini App endpoints gone (404).
- `tests/vulquantafs/utils/test_memlimit.py`, `tests/vulquantafs/test_startup.py`
  — budget signals; banner completeness and secret absence.
- Existing suite must stay green: the only removed surface is the Mini
  App frontend, its two manager endpoints, and their tests.
