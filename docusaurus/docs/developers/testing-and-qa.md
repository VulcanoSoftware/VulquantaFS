---
sidebar_position: 3
title: Local Testing & Quality Assurance
description: Guide to running unit tests, static typechecking, linting, and smoke tests locally.
---

# 🧪 Local Testing & Quality Assurance

VulquantaFS maintains high test coverage and strict type safety. All code changes must pass unit tests, type checks, and linter rules before being merged.

---

## Testing Pipeline Overview

Commands to run before submitting any code:

```bash
# 1. Run unit tests
poetry run pytest

# 2. Run static type checker
poetry run mypy .

# 3. Run linter and code style checks
poetry run ruff check .
```

---

## 1. Running Unit Tests with `pytest`

The test suite contains over 75 test modules covering all subsystems (`tests/`).

### Basic Test Invocations

The tests read a configuration through the environment. The Makefile targets set it for you:

```bash
make test   # VULQUANTAFS_DATA_DIR=. VULQUANTAFS_CONFIG_FILE=config-test.yaml pytest
make cov    # same, with --cov --cov-report=term-missing
```

When invoking `pytest` directly, export the variables first — without them many test modules fail at collection because no config file is found:

```bash
VULQUANTAFS_DATA_DIR=. VULQUANTAFS_CONFIG_FILE=config-test.yaml poetry run pytest
```

Run the complete test suite:
```bash
make test
```

Run a specific test file:
```bash
poetry run pytest tests/vulquantafs/core/test_local_cache.py
```

Run a specific test function with verbose output:
```bash
poetry run pytest tests/vulquantafs/core/test_replication.py -k "test_reads_fall_over_to_the_replica" -v
```

Generate test coverage report:
```bash
poetry run pytest --cov=vulquantafs --cov-report=term-missing
```

---

## 2. Testing with In-Memory Fake Stores (`tests/fakes/store.py`)

You **do not need live Telegram or Discord API tokens** to write or run unit tests!

VulquantaFS provides a feature-rich in-memory fake store implementation in `tests/fakes/store.py`:
- `FakeStore`: Implements `IStore` entirely in memory.
- Configurable capabilities (`max_part_bytes`, `max_text_chars`, `supports_server_copy`).
- Fault injection: Simulate network timeouts, `FloodWait` rate limits, transient channel errors, or dead stores.

Example unit test using `FakeStore` (`pytest-asyncio` runs in `auto` mode, so async tests need no marker):

```python
from tests.fakes.store import FakeStore


async def test_fake_store_send_and_fetch():
    # A fake Discord channel: 10 MB parts, no server-side copy
    store = FakeStore(
        key="dc:123456",
        backend_name="discord",
        max_part_bytes=10_000_000,
        max_text_chars=2000,
        server_copy=False,
    )

    msg_id = await store.send_text("Hello VulquantaFS")
    [message] = await store.get_messages([msg_id])
    assert message.text == "Hello VulquantaFS"
```

Fault injection is a set of method names: `store.fail.add("download_file")` makes the next `download_file` calls raise, which is how the replication and failover tests simulate network trouble.

---

## 3. System Tests (`tests/system/`)

The unit tests prove each part by itself. The system tests start the **whole server in its own process**, real protocols, journals, queue and metadata store included, and only replace the outside world: `tests/system/world.py` plays Telegram, Discord, GitHub and GitLab over HTTP. What such a service accepted survives a killed server, and it can be made slow, unreliable or silent while transfers run.

| File | What it does |
| :--- | :--- |
| `test_busy_server.py` | Many files at once over WebDAV and SFTP while a service goes away; checks every byte, every listing, and that each store alone holds everything afterwards |
| `test_power_cut.py` | Kills the server (`SIGKILL`) in the middle of its work, several times; what a client was told is done must still be there |
| `test_random_operations.py` | Random operations by several clients, compared with a plain dictionary |
| `test_metadata_outage.py` | Changes files and folders while GitHub or GitLab refuses, hangs, reports a broken storage or limits requests, and kills the server on top |
| `test_gitlab_token.py` | Renews a GitLab token while the server runs, and goes on with it in a new server process with a copy of the data directory |
| `test_real_clients.py` | `rclone` (copy, check, sync, move) and the WebDAV compliance suite `litmus` |
| `test_impatient_client.py` | A client that gives up after 20 seconds without a byte, as FileZilla does, while stores are slow or away |
| `test_downloads.py` | Ranges, empty files and dates in WebDAV answers |
| `test_endurance.py` | Ordinary work for as long as you ask, watching memory and open files |

```bash
export VULQUANTAFS_DATA_DIR=. VULQUANTAFS_CONFIG_FILE=config-test.yaml
poetry run pytest tests/system                    # about half an hour
VULQUANTAFS_TEST_SEEDS="41 42" poetry run pytest tests/system/test_random_operations.py
VULQUANTAFS_ENDURANCE_MINUTES=60 poetry run pytest -s tests/system/test_endurance.py
```

Random operations and power cuts run for four places to keep the metadata: GitHub, GitHub with a copy on GitLab, GitLab with a copy on GitHub, and GitLab alone.

`rclone` and `litmus` are skipped when they are not installed. Every push runs these tests next to the unit tests; the *Endurance* workflow runs an hour of work and twenty new seeds every night, and can be started by hand. The fake services know nothing of the real ones' quirks, so the [manual procedure](./endurance-and-failover-testing.md) stays worthwhile before a release.

`litmus` has two suites that are left out: locks are only pretended (a `LOCK` always succeeds), and properties of a client's own are not stored.

---

## 4. Static Typechecking with `mypy`

VulquantaFS uses strict `mypy` configuration for full static type coverage:

```bash
poetry run mypy .
# or use the Makefile shortcut
make mypy
```

Ensure no type errors (`Success: no issues found in XX source files`) remain.

---

## 5. Linting & Code Style with `ruff`

VulquantaFS uses **Ruff** for fast linting and code formatting:

```bash
# Check code for lint errors
poetry run ruff check .

# Auto-fix fixable lint errors
poetry run ruff check --fix .

# Makefile shortcut
make ruff
```

---

## 6. Docker Smoke Check Script (`scripts/docker_smoke_check.py`)

To verify that a built Docker image or container starts properly and serves SFTP/WebDAV requests:

```bash
docker run --rm -v "$PWD/scripts:/app/scripts:ro" <namespace>/vulquantafs:latest \
  python scripts/docker_smoke_check.py
```

---

## 6. Bulk & Failover Testing

Everything above is offline and fast. None of it proves that a real client moving twenty thousand files over SFTP survives a backend going away for five minutes. That needs a live setup, a few hours, and root on the test host: see [Endurance & Failover Testing](./endurance-and-failover-testing.md).
