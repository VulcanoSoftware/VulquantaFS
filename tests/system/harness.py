"""Start, kill and use a complete server from a test."""

import asyncio
import base64
import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote

import aiohttp
import asyncssh
import pytest
import yaml

from tests.system.world import World

ROOT = Path(__file__).resolve().parents[2]
USER, PASSWORD = "me", "secret"
FILESYSTEM = "files"
# The size of a file no store answers for at the moment.
UNKNOWN = -1


ENCRYPTION = {
    "enabled": True,
    "encrypt_names": True,
    "passphrase": "geheim",
    "master_salt_file": "master.salt",
}
# Where the metadata is kept; see ``ServerProcess._config``.
LAYOUTS = ("github", "github, copy on gitlab", "gitlab", "gitlab only")


def layouts(seeds: Sequence[str], fewer: Sequence[str]) -> Any:
    """Run a test for every layout and seed. Ordinary runs, which bring no
    seeds of their own, try the layouts with GitLab with ``fewer`` of them."""
    asked = os.environ.get("VULQUANTAFS_TEST_SEEDS", "").split()
    return pytest.mark.parametrize(
        "server, seed",
        [
            pytest.param({"metadata": layout}, seed, id=f"{layout}-{seed}")
            for layout in LAYOUTS
            for seed in asked or (seeds if layout == "github" else fewer)
        ],
        indirect=["server"],
    )


def _free_ports() -> Tuple[int, int]:
    # Both at once, or the second may be the first again.
    with socket.socket() as one, socket.socket() as other:
        for sock in (one, other):
            sock.bind(("127.0.0.1", 0))
        return one.getsockname()[1], other.getsockname()[1]


class ServerProcess:
    """The server in its own process, with its own data directory.

    The directory outlives the process, so ``kill`` followed by ``start`` is
    a power cut and a reboot.
    """

    def __init__(
        self,
        world: World,
        folder: Path,
        env: Optional[Dict[str, str]] = None,
        **settings,
    ) -> None:
        self.world, self.folder, self.env = world, folder, env or {}
        self.http, self.sftp = _free_ports()
        self.log = folder / "server.log"
        self.process: Optional[subprocess.Popen] = None
        (folder / "data").mkdir(parents=True, exist_ok=True)
        self.configure(**settings)

    def configure(self, **settings) -> None:
        """Used from the next start on."""
        text = yaml.safe_dump(self._config(**settings))
        (self.folder / "config.yaml").write_text(text)

    def _config(
        self,
        vulquantafs: Optional[dict] = None,
        metadata: str = "github",
        gitlab_repo: Optional[dict] = None,
        **filesystem,
    ) -> dict:
        def github(repo: str, **more) -> dict:
            settings = {"repo": repo, "commit": "main", "access_token": "x", **more}
            return {"type": "github_repo", "github_repo": settings}

        def gitlab(repo: str, **more) -> dict:
            settings = {
                "repo": repo,
                "branch": "main",
                "access_token": "x",
                "base_url": self.world.url,
                "requests_per_second": 100,
                **(gitlab_repo or {}),
                **more,
            }
            return {"type": "gitlab_repo", "gitlab_repo": settings}

        # The first is the primary, the others hold a copy.
        tree, *copies = {
            "github": [github("me/tree"), github("me/document", layout="document")],
            "github, copy on gitlab": [github("me/tree"), gitlab("me/tree")],
            "gitlab": [
                gitlab("me/tree"),
                github("me/tree"),
                gitlab("me/document", layout="document"),
            ],
            "gitlab only": [gitlab("me/tree")],
        }[metadata]

        return {
            "backends": {
                "telegram": {
                    "api_id": 1,
                    "api_hash": "x",
                    "bot": {"session_file": "bot.session", "tokens": ["x"]},
                    "delete_messages_on_remove": True,
                },
                "discord": {"bot_tokens": ["x"], "delete_messages_on_remove": True},
            },
            "stores": {
                "tg": {"backend": "telegram", "channel": "-1001"},
                "dc": {"backend": "discord", "channel": "2002"},
            },
            "filesystems": {
                FILESYSTEM: {
                    "primary": "tg",
                    "mirrors": ["dc"],
                    "sync": "tee",
                    "metadata": tree,
                    "metadata_mirrors": copies,
                    **filesystem,
                }
            },
            "vulquantafs": {
                "users": {USER: {"password": PASSWORD, "readonly": False}},
                "jwt": {"secret": "x" * 32, "algorithm": "HS256", "life": 3600},
                "server": {"host": "127.0.0.1", "port": self.http},
                "sftp": {"enabled": True, "host": "127.0.0.1", "port": self.sftp},
                # The tests stay off the internet.
                "bandwidth": {"speedtest": {"enabled": False}},
                **(vulquantafs or {}),
            },
        }

    async def start(self) -> None:
        env = dict(os.environ)
        for name in list(env):
            if name.lower().endswith("_proxy"):
                del env[name]
        env.update(
            VULQUANTAFS_DATA_DIR=str(self.folder / "data"),
            VULQUANTAFS_CONFIG_FILE=str(self.folder / "config.yaml"),
            VULQUANTAFS_TEST_WORLD=self.world.url,
            PYTHONPATH=str(ROOT),
            **self.env,
        )
        with self.log.open("ab") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "tests.system.server_process"],
                cwd=self.folder,
                env=env,
                stdout=log,
                stderr=log,
            )
        async with asyncio.timeout(60):
            for port in (self.http, self.sftp):
                while True:
                    assert self.process.poll() is None, self.tail()
                    try:
                        _, writer = await asyncio.open_connection("127.0.0.1", port)
                        writer.close()
                        break
                    except OSError:
                        await asyncio.sleep(0.05)

    def tail(self, lines: int = 60) -> str:
        return "\n".join(self.log.read_text(errors="replace").splitlines()[-lines:])

    async def _ended(self) -> int:
        assert self.process is not None
        code = await asyncio.to_thread(self.process.wait, 60)
        self.process = None
        return code

    async def kill(self) -> None:
        """What a power cut does: no handler runs, nothing is flushed."""
        assert self.process is not None
        self.process.send_signal(signal.SIGKILL)
        await self._ended()

    async def stop(self) -> int:
        assert self.process is not None
        self.process.send_signal(signal.SIGTERM)
        return await self._ended()

    async def close(self) -> None:
        if self.process is not None:
            self.process.kill()
            await self._ended()

    def memory_mb(self) -> float:
        assert self.process is not None
        status = Path(f"/proc/{self.process.pid}/status").read_text()
        kib = next(x for x in status.splitlines() if x.startswith("VmRSS"))
        return int(kib.split()[1]) / 1024


class Refused(Exception):
    """The server said no, or went away: the client knows nothing was stored."""


class WebDAV:
    """A WebDAV client that reports what the server answered."""

    def __init__(self, session: aiohttp.ClientSession, server: ServerProcess) -> None:
        self.session = session
        self.base = f"http://127.0.0.1:{server.http}/webdav/{FILESYSTEM}"

    async def request(
        self, method: str, path: str, ok: tuple, data=None, headers=None
    ) -> bytes:
        try:
            async with self.session.request(
                method, self.base + quote(path), data=data, headers=headers
            ) as resp:
                body = await resp.read()
                if resp.status not in ok:
                    raise Refused(f"{method} {path}: {resp.status} {body[:200]!r}")
                return body
        except (aiohttp.ClientError, TimeoutError) as ex:
            raise Refused(f"{method} {path}: {type(ex).__name__} {ex}") from ex

    async def put(self, path: str, data) -> None:
        await self.request("PUT", path, (200, 201, 204), data)

    async def get(self, path: str) -> bytes:
        return await self.request("GET", path, (200,))

    async def mkdir(self, path: str) -> None:
        await self.request("MKCOL", path, (201,))

    async def remove(self, path: str) -> None:
        await self.request("DELETE", path, (200, 204))

    rmdir = remove

    async def rename(self, old: str, new: str) -> None:
        target = {"Destination": self.base + quote(new), "Overwrite": "F"}
        await self.request("MOVE", old, (201, 204), headers=target)

    async def copy(self, old: str, new: str) -> None:
        target = {"Destination": self.base + quote(new), "Overwrite": "F"}
        await self.request("COPY", old, (201, 204), headers=target)

    async def list(self, path: str) -> Dict[str, Optional[int]]:
        """Name to size; ``None`` for a folder, ``UNKNOWN`` when not given."""
        from urllib.parse import unquote, urlsplit

        from lxml import etree

        body = await self.request("PROPFIND", path, (207,), headers={"Depth": "1"})
        found: Dict[str, Optional[int]] = {}
        dav = {"d": "DAV:"}
        for entry in etree.fromstring(body).iterfind("d:response", dav):
            href = unquote(urlsplit(entry.findtext("d:href", "", dav)).path)
            if href.strip("/") == f"webdav/{FILESYSTEM}{path}".rstrip("/"):
                continue  # the folder itself
            name = href.rstrip("/").rsplit("/", 1)[-1]
            folder = entry.find(".//d:collection", dav) is not None
            size = entry.findtext(".//d:getcontentlength", None, dav)
            found[name] = None if folder else int(size) if size else UNKNOWN
        return found


class SFTP:
    """The same operations over SFTP."""

    def __init__(self, client: asyncssh.SFTPClient) -> None:
        self._client = client

    @contextlib.asynccontextmanager
    async def _errors(self, what: str):
        try:
            yield
        except (asyncssh.Error, OSError, TimeoutError) as ex:
            raise Refused(f"{what}: {type(ex).__name__} {ex}") from ex

    async def put(self, path: str, data) -> None:
        async with self._errors(f"put {path}"):
            async with self._client.open(f"/{FILESYSTEM}{path}", "wb") as handle:
                if isinstance(data, bytes):
                    await handle.write(data)
                else:
                    async for piece in data:
                        await handle.write(piece)

    async def get(self, path: str) -> bytes:
        async with self._errors(f"get {path}"):
            async with self._client.open(f"/{FILESYSTEM}{path}", "rb") as handle:
                return await handle.read()

    async def mkdir(self, path: str) -> None:
        async with self._errors(f"mkdir {path}"):
            await self._client.mkdir(f"/{FILESYSTEM}{path}")

    async def remove(self, path: str) -> None:
        async with self._errors(f"remove {path}"):
            await self._client.remove(f"/{FILESYSTEM}{path}")

    async def rmdir(self, path: str) -> None:
        async with self._errors(f"rmdir {path}"):
            await self._client.rmdir(f"/{FILESYSTEM}{path}")

    async def rename(self, old: str, new: str) -> None:
        async with self._errors(f"rename {old}"):
            await self._client.rename(f"/{FILESYSTEM}{old}", f"/{FILESYSTEM}{new}")

    async def list(self, path: str) -> Dict[str, Optional[int]]:
        async with self._errors(f"list {path}"):
            entries: List[asyncssh.SFTPName] = list(
                await self._client.readdir(f"/{FILESYSTEM}{path}")
            )
        return {
            str(e.filename): (
                None
                if e.attrs.type == asyncssh.FILEXFER_TYPE_DIRECTORY
                else UNKNOWN if e.attrs.size is None else e.attrs.size
            )
            for e in entries
            if e.filename not in (".", "..")
        }


async def end(tasks: Iterable["asyncio.Task[Any]"]) -> None:
    """Cancel clients at work.

    More than once if need be: closing a file on a connection that is gone
    raises, and that error takes the place of the cancellation."""
    left = set(tasks)
    async with asyncio.timeout(60):
        while left:
            for task in left:
                task.cancel()
            _, left = await asyncio.wait(left, timeout=1)


@contextlib.asynccontextmanager
async def webdav(server: ServerProcess, timeout: float = 60) -> AsyncIterator[WebDAV]:
    login = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
    async with aiohttp.ClientSession(
        headers={"Authorization": f"Basic {login}"},
        timeout=aiohttp.ClientTimeout(total=timeout),
    ) as session:
        yield WebDAV(session, server)


@contextlib.asynccontextmanager
async def sftp(server: ServerProcess) -> AsyncIterator[SFTP]:
    async with asyncssh.connect(
        "127.0.0.1",
        server.sftp,
        username=USER,
        password=PASSWORD,
        known_hosts=None,
        client_keys=None,
        config=None,
    ) as connection:
        async with connection.start_sftp_client() as client:
            yield SFTP(client)


@contextlib.asynccontextmanager
async def clients(server: ServerProcess):
    async with webdav(server) as dav, sftp(server) as ssh:
        yield {"webdav": dav, "sftp": ssh}


async def queue_is_empty(server: ServerProcess, limit: float = 60) -> None:
    """Wait until every store has its copy again."""
    async with aiohttp.ClientSession() as session:
        login = {"username": USER, "password": PASSWORD}
        base = f"http://127.0.0.1:{server.http}"
        async with session.post(f"{base}/login", json=login) as resp:
            token = (await resp.json())["token"]
        headers = {"Authorization": f"Bearer {token}"}
        deadline = time.monotonic() + limit
        while True:
            async with session.get(
                f"{base}/api/replication/queue", headers=headers
            ) as resp:
                queue = await resp.json()
            if not any(queue.values()):
                return
            assert time.monotonic() < deadline, f"still queued: {str(queue)[:2000]}"
            await asyncio.sleep(0.2)
