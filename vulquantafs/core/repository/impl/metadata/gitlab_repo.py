"""The metadata tree as one JSON document in a GitLab repository.

``gitlab_repo`` is the GitLab sibling of the pinned-message store: the
whole tree is serialized into a single file (``metadata.json`` by
default) and rewritten on every push. Unlike ``github_repo`` -- which
mirrors the tree into the repository's own directory structure and
writes incrementally -- this is a blob store, which makes it a
drop-in redundant copy next to any other metadata store in the
replicated metadata layer.

Talks to the GitLab REST API over ``aiohttp`` (already a dependency);
no GitLab client library is added. Works with gitlab.com and
self-hosted instances (``base_url``).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Optional
from urllib.parse import quote

import aiohttp

from vulquantafs import faults, netproxy
from vulquantafs.config import GitlabRepoConfig
from vulquantafs.core.model import TGFSMetadata
from vulquantafs.core.repository.impl.metadata.gitlab_throttle import gate_for
from vulquantafs.core.repository.impl.metadata.gitlab_token import tokens
from vulquantafs.core.repository.interface import IMetaDataRepository
from vulquantafs.crypto.metadata_blob import (
    decrypt_metadata_blob,
    encrypt_metadata_blob,
    is_encrypted_metadata_blob,
)
from vulquantafs.errors import MetadataNotInitialized, NoStoredMetadata, TechnicalError
from vulquantafs.redact import mask_text

logger = logging.getLogger(__name__)

# One push, one HTTP round trip; a slow GitLab must not hold a WebDAV
# write hostage for minutes.
REQUEST_TIMEOUT_SECONDS = 60.0

# The branch-root file holding the replication queue snapshot; the same
# path the github_repo store uses, so both stores carry an identical
# interchangeable copy.
REPLICATION_BACKUP_PATH = "replication-queue-backup.b64"


class _TokenRefused(TechnicalError):
    """GitLab answered 401."""


class GitlabRepoMetadataRepository(IMetaDataRepository):
    batch_mirror_writes = True

    def __init__(
        self,
        config: GitlabRepoConfig,
        blob_key: Optional[bytes] = None,
        legacy_blob_key: Optional[bytes] = None,
    ):
        super().__init__()
        self._config = config
        self._gate = gate_for(config.base_url, config.requests_per_second)
        # AES-256-GCM key for the blob when at-rest encryption is enabled;
        # ``None`` stores the document as plain JSON. The legacy key opens
        # blobs left behind by tgdcfs before the rebrand.
        self._blob_key = blob_key
        self._legacy_blob_key = legacy_blob_key
        self._session: Optional[aiohttp.ClientSession] = None
        # Whether the document exists in the repo; ``None`` until the first
        # successful read or write answered the question.
        self._exists: Optional[bool] = None
        # The same question for the replication queue snapshot.
        self._backup_exists: Optional[bool] = None

    @property
    def _project_id(self) -> str:
        return quote(self._config.repo, safe="")

    @property
    def _file_url(self) -> str:
        return (
            f"{self._config.base_url}/api/v4/projects/{self._project_id}"
            f"/repository/files/{quote(self._config.file_path, safe='')}"
        )

    @property
    def _backup_file_url(self) -> str:
        return (
            f"{self._config.base_url}/api/v4/projects/{self._project_id}"
            f"/repository/files/{quote(REPLICATION_BACKUP_PATH, safe='')}"
        )

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
                **netproxy.aiohttp_session_kwargs("gitlab"),
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def write_in_cooldown(self) -> bool:
        return self._gate.in_cooldown()

    @staticmethod
    def _proxy_kwargs() -> dict:
        # Only an https:// proxy is a per-request setting; the others live in
        # the session's connector.
        proxy = netproxy.aiohttp_request_proxy("gitlab")
        return {"proxy": proxy} if proxy else {}

    async def _request(
        self, method: str, url: str, *, json_body: Optional[dict] = None
    ) -> Optional[dict]:
        """One API call; ``None`` when the file (or project) does not exist,
        the parsed body otherwise."""
        token = tokens().current(self._config.access_token)
        try:
            return await self._send(method, url, json_body, token)
        except _TokenRefused:
            # Renewed a moment ago? GitLab did nothing, so ask once more.
            newer = await asyncio.to_thread(
                tokens().recover, self._config.access_token, token
            )
            if newer is None:
                raise
            return await self._send(method, url, json_body, newer)

    async def _send(
        self, method: str, url: str, json_body: Optional[dict], token: str
    ) -> Optional[dict]:
        session = await self._ensure_session()
        ticket = await self._gate.acquire_async()
        answered = False
        try:
            # A simulated GitLab outage: the request fails like an
            # unreachable server (and is handled as such below).
            await faults.gate(
                "gitlab", f"{method} request", aiohttp.ClientConnectionError
            )
            async with session.request(
                method,
                url,
                json=json_body,
                headers={"PRIVATE-TOKEN": token},
                **self._proxy_kwargs(),
            ) as resp:
                limited = self._gate.finish(ticket, resp.status, resp.headers)
                answered = True
                if limited is not None:
                    raise limited
                if resp.status == 404:
                    return None
                body = await resp.text()
                if (
                    method == "PUT"
                    and resp.status == 400
                    and "with this name doesn't exist" in body
                ):
                    # What GitLab says to an update of a file it lacks.
                    return None
                if resp.status >= 400:
                    refused = resp.status == 401
                    raise (_TokenRefused if refused else TechnicalError)(
                        f"GitLab API {method} {url.split('/api/v4/')[-1]} "
                        f"returned {resp.status}: {body[:500]}"
                    )
                return json.loads(body) if body else {}
        except _request_errors() as ex:
            # A failing proxy is a failed request like any other: it never
            # turns into a direct connection.
            # aiohttp puts the proxy URL, password included, in the error
            # text of an https proxy; mask it before it reaches a log.
            raise TechnicalError(
                f"GitLab API request failed: {mask_text(str(ex))}"
            ) from None
        except json.JSONDecodeError as ex:
            raise TechnicalError(f"GitLab API returned invalid JSON: {ex}") from ex
        finally:
            if not answered:
                self._gate.finish(ticket, None, {})

    async def get(self) -> TGFSMetadata:
        params = f"?ref={quote(self._config.branch, safe='')}"
        data = await self._request("GET", self._file_url + params)
        if data is None:
            # A token without access gets the same 404 as a document that does
            # not exist yet.
            project = f"{self._config.base_url}/api/v4/projects/{self._project_id}"
            if await self._request("GET", project) is None:
                raise TechnicalError(
                    f"The GitLab project {self._config.repo} does not exist, or "
                    f"the access token may not see it"
                )
            self._exists = False
            raise NoStoredMetadata(
                f"{self._config.repo}@{self._config.branch}:{self._config.file_path}"
            )
        self._exists = True
        try:
            text = base64.b64decode(data["content"]).decode()
            if self._blob_key is not None:
                text = decrypt_metadata_blob(
                    self._blob_key, text, legacy_key=self._legacy_blob_key
                ).decode()
            return TGFSMetadata.from_dict(json.loads(text))
        except TechnicalError:
            raise
        except Exception as ex:
            raise TechnicalError(
                f"Could not parse the metadata document of "
                f"{self._config.repo}@{self._config.branch}: {ex}"
            ) from ex

    async def push(self) -> None:
        if not self.metadata:
            raise MetadataNotInitialized()

        data = json.dumps(self.metadata.to_dict()).encode()
        text = (
            encrypt_metadata_blob(self._blob_key, data)
            if self._blob_key is not None
            else data.decode()
        )
        payload_base = {
            "branch": self._config.branch,
            "content": text,
            "commit_message": "Update VulquantaFS metadata",
            "encoding": "text",
        }
        # Update when the document exists; create on the first push into a
        # fresh repo. Both directions fall back once, so a race with
        # another writer or a stale ``_exists`` heals itself.
        if self._exists is False:
            try:
                await self._create(payload_base)
            except TechnicalError as ex:
                # An earlier create may have landed although its answer got
                # lost; asking for the same create forever would fail forever.
                if "already exists" not in str(ex):
                    raise
                if not await self._update(payload_base):
                    raise
        else:
            updated = await self._update(payload_base)
            if not updated:
                await self._create(payload_base)

    async def _update(self, payload: dict) -> bool:
        body = await self._request("PUT", self._file_url, json_body=payload)
        if body is None:
            self._exists = False
            return False
        self._exists = True
        return True

    async def _create(self, payload: dict) -> None:
        body = await self._request("POST", self._file_url, json_body=payload)
        if body is None:
            # A 404 on create is GitLab saying the branch or project does
            # not exist; that is not recoverable here.
            raise TechnicalError(
                f"Could not create {self._config.file_path} in "
                f"{self._config.repo}@{self._config.branch}: not found"
            )
        self._exists = True

    async def push_full(self) -> None:
        # A blob store has no partial state to reconcile.
        await self.push()

    async def store_replication_backup(self, data: bytes) -> bool:
        """Commit one snapshot of the replication queue to the branch root.

        The payload travels as text, exactly as the github_repo store
        commits it, so both stores carry an interchangeable copy: sealed
        with the metadata blob key when at-rest encryption is enabled --
        the snapshot names files -- and base64-encoded otherwise.
        Replaces the previous snapshot in place; ``False`` when the
        project or branch does not exist, since without one there is
        nothing worth backing up."""
        if self._blob_key is not None:
            text = encrypt_metadata_blob(self._blob_key, data)
        else:
            text = base64.b64encode(data).decode("ascii")
        payload = {
            "branch": self._config.branch,
            "content": text,
            "commit_message": "Back up the replication queue",
        }
        if self._backup_exists is False:
            try:
                return await self._create_backup(payload)
            except TechnicalError as ex:
                if "already exists" not in str(ex):
                    raise
        updated = await self._request("PUT", self._backup_file_url, json_body=payload)
        if updated is None:
            return await self._create_backup(payload)
        self._backup_exists = True
        return True

    async def _create_backup(self, payload: dict) -> bool:
        body = await self._request("POST", self._backup_file_url, json_body=payload)
        if body is None:
            # A 404 on create is GitLab saying the branch or project does
            # not exist; like the github_repo store, that reads as "nothing
            # kept", not as a failure to retry.
            self._backup_exists = False
            return False
        self._backup_exists = True
        return True

    async def load_replication_backup(self) -> Optional[bytes]:
        """The stored snapshot, or ``None`` when there is none."""
        params = f"?ref={quote(self._config.branch, safe='')}"
        data = await self._request("GET", self._backup_file_url + params)
        if data is None:
            self._backup_exists = False
            return None
        self._backup_exists = True
        # GitLab hands out the file's content base64-encoded; the raw
        # bytes are the text the backup stored -- a sealed blob when
        # encryption is on, the base64 payload of a store written before
        # the snapshot was encrypted.
        committed = base64.b64decode(data["content"]).decode("ascii")
        if self._blob_key is not None and is_encrypted_metadata_blob(committed):
            return decrypt_metadata_blob(
                self._blob_key, committed, legacy_key=self._legacy_blob_key
            )
        return base64.b64decode(committed)


def _request_errors() -> tuple[type[BaseException], ...]:
    return (aiohttp.ClientError, *netproxy.client_errors())
