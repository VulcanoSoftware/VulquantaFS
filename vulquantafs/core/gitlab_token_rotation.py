"""Renews the GitLab access tokens of the metadata stores before they expire.

GitLab revokes a token the moment it is rotated, and answers an attempt to
rotate a token that was revoked already by revoking its whole family, the
working successor included ("automatic reuse detection"). Only the rotate
request does that: asking for a revoked token's details is a plain 401. So
every rotate request here comes straight after GitLab confirmed that the token
is still active, and everything that could still send a second one is ruled out:

* stores with the same token are one renewal (``_groups``);
* servers that share a data directory take turns (``GitlabTokens.lock``);
* servers that share only the repository claim the renewal there first, by
  creating a branch, which succeeds for one of them (``_claim``);
* a request without a clear answer may still be at work, so it is not followed
  by another one for a while (``Attempt``, recorded before the request).

See https://docs.gitlab.com/api/personal_access_tokens/. The same endpoints
serve project and group access tokens, which GitLab keeps as personal access
tokens of a bot user.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Tuple,
)
from urllib.parse import quote

import requests

from vulquantafs import faults
from vulquantafs.config import GitlabRepoConfig, MetadataType
from vulquantafs.core.repository.impl.metadata.gitlab_throttle import (
    GitlabRateLimited,
    gate_for,
)
from vulquantafs.core.repository.impl.metadata.gitlab_token import (
    GitlabTokens,
    StateUnreadable,
    tokens,
)
from vulquantafs.core.repository.impl.metadata.gitlab_tree import _GitlabApi

if TYPE_CHECKING:
    from vulquantafs.config import Config

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 24 * 3600.0
# After a check that could not be completed (GitLab away, another server busy).
RETRY_INTERVAL_SECONDS = 3600.0
# A new token that could not be written is offered to the disk this often.
SAVE_RETRY_SECONDS = 60.0
# How long a rotate request without an answer may still be at work at GitLab.
UNCLEAR_PAUSE = timedelta(hours=1)
# The shortest wait when a token is about to expire; see ``_wait``.
SHORTEST_WAIT = timedelta(minutes=1)
REQUEST_TIMEOUT_SECONDS = 60.0
# The first look at the tokens must not hold up the start for longer.
FIRST_LOOK_SECONDS = 10.0
# A claim is made per day, so none is made or used close to midnight (UTC).
CLAIM_PREFIX = "vulquantafs-token-rotation-"
CLAIM_VALID_SECONDS = 300.0  # and the time its requests wait for their turn
MIDNIGHT_MARGIN = timedelta(minutes=10)
# Tried in turn when GitLab refuses the date without naming its limit.
FALLBACK_LIFETIMES = (365, 180, 90, 60, 30, 14, 7)
RIGHTS = {"api", "self_rotate"}


def _turns_seconds(group: List[GitlabRepoConfig]) -> float:
    """How long the requests of one renewal wait because of ``requests_per_second``:
    three to claim each repository, and two for every lifetime that is tried."""
    spacing = max(gate_for(c.base_url, c.requests_per_second).spacing for c in group)
    return spacing * (3 * len(group) + 2 * (len(FALLBACK_LIFETIMES) + 1))


class _Later(Exception):
    """Not possible now; the next check may well succeed."""


class _Unclear(_Later):
    """The token may or may not have been rotated."""


class _Stop(Exception):
    """Needs the user; the message says what to do."""


class _Rejected(Exception):
    """GitLab does not accept the token: ``expired``, ``revoked`` or other."""


class _Answer(NamedTuple):
    status: int
    data: Any
    text: str


class _Info(NamedTuple):
    id: int
    expires: Optional[date]
    created: Optional[date]
    may_rotate: bool


def _parse_day(value: object) -> Optional[date]:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _lower_limit(wanted: date, today: date, message: str) -> Optional[date]:
    """An earlier date GitLab may accept, from its refusal of ``wanted``.

    "must be before 2027-12-31" names the last date that is accepted; older
    versions say "must expire in 365 days", or only that it is invalid."""
    message = re.sub(r"^\s*400\b", "", message)
    options = [
        day
        for text in re.findall(r"\d{4}-\d{2}-\d{2}", message)
        if (day := _parse_day(text)) is not None
    ]
    if not options and (days := re.search(r"\b(\d{1,4})\b", message)):
        # A day less: GitLab may be in a time zone where it is still yesterday.
        options = [today + timedelta(days=int(days[1]) - 1)]
    options += [today + timedelta(days=days) for days in FALLBACK_LIFETIMES]
    return next((day for day in options if today < day < wanted), None)


def _wait(usual: timedelta, now: datetime, expires: Optional[date]) -> timedelta:
    """``usual``, or less when the token expires before it could be used.

    GitLab refuses a token from the start (UTC) of the day it expires."""
    if expires is None:
        return usual
    end = datetime(expires.year, expires.month, expires.day, tzinfo=timezone.utc)
    left = end - now
    if left <= timedelta(0):
        return usual
    return min(usual, max(left / 2, SHORTEST_WAIT))


class GitlabTokenRotator:
    """One check of every token; blocking, so it runs on a worker thread."""

    def __init__(
        self,
        configs: Iterable[GitlabRepoConfig],
        store: Optional[GitlabTokens] = None,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._configs = list(configs)
        self._tokens = store or tokens()
        self._now = now
        self._warned: Dict[str, float] = {}
        self._expires: Dict[str, Optional[date]] = {}
        # The first look may still be going on when the daily checks start. Only
        # for the line above: a renewal must not wait for a slow look.
        self._expires_lock = threading.Lock()
        # Set by the shutdown: start no renewal any more.
        self.stopping = False
        # GitLab may have revoked the old token, and the new one is not saved.
        self.renewing = False

    @classmethod
    def from_config(cls, config: "Config") -> "GitlabTokenRotator":
        return cls(
            meta.gitlab_repo
            for filesystem in config.filesystems.values()
            for meta in filesystem.metadata_stores
            if meta.type == MetadataType.GITLAB_REPO and meta.gitlab_repo is not None
        )

    def check(self, renew: bool = True) -> float:
        """Look at every token, and renew what is due unless told not to.

        Returns the seconds until the next check; never raises."""
        complete = True
        for group in self._groups():
            if self.stopping:
                break
            try:
                self._check_group(group, renew)
            except _Stop as ex:
                self._warn(group, str(ex))
            except _Later as ex:
                complete = False
                logger.warning(
                    "GitLab token of %s: %s; trying again later", _names(group), ex
                )
            except StateUnreadable as ex:
                self._warn(
                    group,
                    f"the renewed tokens in {self._tokens.path} cannot be read "
                    f"({ex}), so it is not renewed. Restore that file, or create a "
                    "new token in GitLab, put it in the config as access_token and "
                    "remove the file",
                )
            except Exception as ex:  # noqa: BLE001 - must not stop the server
                complete = False
                # Only the type: the text of an error could quote the token.
                logger.error(
                    "Checking the GitLab token of %s failed (%s)",
                    _names(group),
                    type(ex).__name__,
                )
        usual = CHECK_INTERVAL_SECONDS if complete else RETRY_INTERVAL_SECONDS
        return self._until_next(timedelta(seconds=usual)).total_seconds()

    def _until_next(self, usual: timedelta) -> timedelta:
        """In time for every token that is still in use."""
        now = self._now()
        used = {self._tokens.current(config.access_token) for config in self._configs}
        with self._expires_lock:
            self._expires = {t: d for t, d in self._expires.items() if t in used}
            days = list(self._expires.values())
        return min([usual, *(_wait(usual, now, day) for day in days)])

    def _groups(self) -> List[List[GitlabRepoConfig]]:
        """The stores by the token they use now, whatever their config says."""
        groups: Dict[str, List[GitlabRepoConfig]] = {}
        for config in self._configs:
            token = self._tokens.current(config.access_token)
            groups.setdefault(token, []).append(config)
        return list(groups.values())

    def _warn(self, group: List[GitlabRepoConfig], text: str) -> None:
        """A warning the user has to act on: at most once a day."""
        message = f"GitLab token of {_names(group)}: {text}."
        last, now = self._warned.get(message), time.monotonic()
        if last is None or now - last >= CHECK_INTERVAL_SECONDS - 60:
            self._warned[message] = now
            logger.warning("%s", message)

    # -- the check ---------------------------------------------------------

    def _check_group(self, group: List[GitlabRepoConfig], renew: bool) -> None:
        if not all(config.token_rotation.enabled for config in group):
            if any(config.token_rotation.enabled for config in group):
                self._warn(
                    group,
                    "automatic renewal is off for one of the stores that share "
                    "this token, so it is not renewed for any of them",
                )
            return
        config = group[0]
        while True:
            token = self._tokens.current(config.access_token)
            try:
                info = self._look(config, token)
                break
            except _Rejected as ex:
                # Renewed by another server in the same data directory?
                if self._tokens.recover(config.access_token, token) is None:
                    raise _Stop(self._rejected(config, token, str(ex))) from None
        with self._expires_lock:
            self._expires[token] = info.expires
        if info.expires is None:
            return
        # Said well before the renewal is due, while there is time to act.
        if not info.may_rotate:
            raise _Stop(
                f"it expires on {info.expires} and cannot be renewed automatically, "
                "because it has neither the api nor the self_rotate scope. "
                + _new_token(config)
                + ", or turn this off with token_rotation: {enabled: false}"
            )
        if problem := self._tokens.storage_problem():
            raise _Stop(_not_stored(info, problem))
        today = self._now().date()
        before = max(c.token_rotation.renew_days_before for c in group)
        if info.created and all(c.access_token != token for c in group):
            # A token made here is as long-lived as GitLab allows. When that is
            # shorter than the margin, renewing it would be due every day.
            lifetime = (info.expires - info.created).days
            before = min(before, max(1, lifetime // 2))
        if (info.expires - today).days > before or not renew or self.stopping:
            return
        self._renew(group, config, token, info, info.expires)

    def _look(self, config: GitlabRepoConfig, token: str) -> _Info:
        """What GitLab says about ``token``; harmless for a revoked one."""
        answer = self._call(config, token, "GET", "/personal_access_tokens/self")
        if answer.status == 401:
            text = answer.text.lower()
            for reason in ("expired", "revoked"):
                if reason in text:
                    raise _Rejected(reason)
            raise _Rejected("refused")
        if 300 <= answer.status < 400:
            raise _Stop(
                f"GitLab redirects {config.base_url} to another address; set "
                "base_url to the final one so the token can be renewed"
            )
        if answer.status in (400, 403, 404, 405):
            raise _Stop(
                "GitLab does not tell when it expires "
                f"(HTTP {answer.status}), so it is not renewed automatically. This "
                "needs a personal, project or group access token and GitLab 16.10 "
                "or newer"
            )
        data = answer.data
        if answer.status != 200 or not isinstance(data, dict) or "id" not in data:
            raise _Later(f"GitLab gave no usable answer (HTTP {answer.status})")
        if data.get("revoked") or data.get("active") is False:
            raise _Rejected("revoked" if data.get("revoked") else "expired")
        expires = _parse_day(data.get("expires_at"))
        if data.get("expires_at") is not None and expires is None:
            raise _Later("GitLab gave an expiry date that cannot be read")
        scopes = data.get("scopes") or []
        # The permissions of a fine-grained token are for GitLab to judge.
        granular = "granular" in scopes or "granular_scopes" in data
        return _Info(
            id=int(data["id"]),
            expires=expires,
            created=_parse_day(data.get("created_at")),
            may_rotate=granular or bool(RIGHTS & set(scopes)),
        )

    def _rejected(self, config: GitlabRepoConfig, token: str, reason: str) -> str:
        if reason == "expired":
            return "it has expired. " + _new_token(config)
        said = "was revoked" if reason == "revoked" else "is not accepted by GitLab"
        if self._tokens.attempt(token) is not None:
            why = "A renewal was interrupted before the new token could be stored"
        elif token != config.access_token:
            why = (
                f"The data directory ({self._tokens.path}) may be an older copy, or "
                "another server renewed the token"
            )
        else:
            why = (
                "Another server with the same token may have renewed it (give every "
                "server its own token), or the renewed token in the data directory "
                f"({self._tokens.path}) was lost"
            )
        return f"it {said}. {why}. {_new_token(config)}"

    # -- the renewal -------------------------------------------------------

    def _renew(
        self,
        group: List[GitlabRepoConfig],
        config: GitlabRepoConfig,
        token: str,
        info: _Info,
        expires: date,
    ) -> None:
        store = self._tokens
        claims: List[Tuple[GitlabRepoConfig, str]] = []
        keep_claims = False
        try:
            with store.lock(5.0):
                store.reload(locked=True)
                store.check_readable(config.access_token)
                if store.current(config.access_token) != token:
                    return  # another server was first; its token is in use now
                now, earlier = self._now(), store.attempt(token)
                # Shorter when the token does not live that long: waiting would
                # lose it for certain.
                if earlier and abs(now - earlier.at) < _wait(
                    UNCLEAR_PAUSE, earlier.at, expires
                ):
                    raise _Later("the outcome of the last renewal is not clear yet")
                # Never a later day than the last one the token works on, so its
                # last renewals have one claim, whatever the clocks say, and can
                # go on until the end of that day.
                last = expires - timedelta(days=1)
                day = min(now.date(), last)
                turns = _turns_seconds(group)
                margin = MIDNIGHT_MARGIN + timedelta(seconds=turns)
                if day < last and (now + margin).date() != day:
                    raise _Later("no renewal is started just before midnight UTC")
                use_before = time.monotonic() + CLAIM_VALID_SECONDS + turns
                name = f"{CLAIM_PREFIX}{info.id}-{day:%Y%m%d}"
                mine = earlier.claims if earlier else []
                self._claim(group, token, name, name in mine, claims)
                # Left by an attempt on an earlier day.
                old = [(c, n) for c in group for n in mine if n != name]
                if all(claim != name for _, claim in claims):
                    self._warn(
                        group,
                        "it is renewed without a marker for other servers, because "
                        "no branch can be created in the repository. That is fine "
                        "when only this server uses the token; otherwise give every "
                        "server its own",
                    )
                try:
                    self._exchange(
                        group, config, token, info, expires, use_before, name
                    )
                except _Unclear:
                    keep_claims = True
                    raise
                claims += old
        except TimeoutError:
            raise _Later("another server is checking it") from None
        except OSError as ex:
            reason = ex.strerror or type(ex).__name__
            raise _Stop(
                _not_stored(info, f"{store.path} cannot be written ({reason})")
            ) from None
        finally:
            if not keep_claims:
                self._release(store.current(config.access_token), claims)

    def _claim(
        self,
        group: List[GitlabRepoConfig],
        token: str,
        name: str,
        mine: bool,
        claims: List[Tuple[GitlabRepoConfig, str]],
    ) -> None:
        """Keep out a server with the same token but another data directory.

        Creating a branch succeeds only once. A repository that does not allow
        it (or has no branch yet) cannot be claimed by the other one either;
        the check right before the request is the protection then."""
        seen = set()
        for config in sorted(group, key=lambda c: (c.base_url, c.repo, c.branch)):
            if (config.base_url, config.repo) in seen:
                continue
            seen.add((config.base_url, config.repo))
            branches = f"{_project(config)}/repository/branches"
            # Creating a branch in an empty repository would fill it.
            source = self._call(
                config, token, "GET", f"{branches}/{quote(config.branch, safe='')}"
            )
            made = source
            if source.status == 200:
                body = {"branch": name, "ref": config.branch, "skip_ci": True}
                made = self._call(config, token, "POST", branches, body)
            if made.status in (200, 201) and made is not source:
                claims.append((config, name))
            elif made.status == 400:
                taken = self._call(config, token, "GET", f"{branches}/{name}")
                if taken.status == 200 and not mine:
                    raise _Later("another server with the same token is renewing it")
                if taken.status == 200:
                    claims.append((config, name))
                elif taken.status != 404:
                    raise _Later(f"GitLab is not available (HTTP {taken.status})")
            elif made.status not in (403, 404, 422):
                raise _Later(f"GitLab is not available (HTTP {made.status})")

    def _release(self, token: str, claims: List[Tuple[GitlabRepoConfig, str]]) -> None:
        for config, name in claims:
            path = f"{_project(config)}/repository/branches/{quote(name, safe='')}"
            # Harmless when it stays: a claim counts for one token on one day.
            with contextlib.suppress(_Later):
                self._call(config, token, "DELETE", path)

    def _exchange(
        self,
        group: List[GitlabRepoConfig],
        config: GitlabRepoConfig,
        token: str,
        info: _Info,
        expires: date,
        use_before: float,
        claim: str,
    ) -> None:
        store = self._tokens
        today = self._now().date()
        lifetime = min(c.token_rotation.lifetime_days for c in group)
        wanted: Optional[date] = today + timedelta(days=lifetime)
        while True:
            if wanted is None or wanted <= expires:
                raise _Stop(
                    f"it expires on {expires}, and GitLab does not allow a new "
                    "one that is valid for longer yet"
                )
            # Right before every request: is it still the active token?
            try:
                if self._look(config, token).id != info.id:
                    raise _Later("GitLab answered for another token")
            except _Rejected:
                raise _Later("it was renewed or revoked elsewhere") from None
            # Before looking at ``stopping``: the shutdown does it the other way
            # round, so one of the two always sees the other.
            self.renewing = True
            try:
                if self.stopping or time.monotonic() > use_before:
                    raise _Later("the renewal was postponed")
                store.begin(token, self._now(), [claim])
                try:
                    answer = self._call(
                        config,
                        token,
                        "POST",
                        "/personal_access_tokens/self/rotate",
                        {"expires_at": wanted.isoformat()},
                        send_before=use_before,
                    )
                except _Unclear:
                    raise
                except _Later:  # not sent, or refused by the rate limit
                    store.cancel(token)
                    raise
                if answer.status in (200, 201):
                    self._accept(group, token, answer)
                    return
            finally:
                self.renewing = False
            if answer.status == 408 or not 400 <= answer.status < 500:
                raise _Unclear(
                    f"GitLab answered HTTP {answer.status} to the renewal, so it is "
                    "not clear whether it happened"
                )
            store.cancel(token)
            message = _message(answer)
            if answer.status == 400 and "expir" in message.lower():
                wanted = _lower_limit(wanted, today, message)
                continue
            if answer.status == 403:
                raise _Stop(
                    f"it expires on {expires} and GitLab does not allow it to "
                    "renew itself; it needs the api or the self_rotate scope. "
                    + _new_token(config)
                )
            shown = message.replace(token, "***")[:200]
            raise _Stop(
                f"it expires on {expires} and GitLab refused to renew it "
                f"(HTTP {answer.status}: {shown}). {_new_token(config)}"
            )

    def _accept(
        self, group: List[GitlabRepoConfig], token: str, answer: _Answer
    ) -> None:
        store = self._tokens
        data = answer.data if isinstance(answer.data, dict) else {}
        successor = data.get("token")
        if not isinstance(successor, str) or not successor or successor == token:
            raise _Unclear("GitLab answered the renewal without a new token")
        until = _parse_day(data.get("expires_at")) or "an unknown date"
        try:
            store.replace(token, successor)
        except OSError as ex:
            logger.error(
                "The GitLab token of %s was renewed, but the new one could NOT be "
                "saved to %s (%s). It is in use now and lost when the server stops: "
                "make that directory writable, saving is tried every minute",
                _names(group),
                store.path,
                ex.strerror or type(ex).__name__,
            )
            return
        logger.info(
            "Renewed the GitLab token of %s; the new one is valid until %s and "
            "stored in %s. The token in the config no longer works by itself, so "
            "keep that file",
            _names(group),
            until,
            store.path,
        )

    def save_pending(self) -> bool:
        """Write a new token the disk refused; ``True`` when none is left."""
        if not self._tokens.unsaved:
            return True
        try:
            self._tokens.save_pending()
        except OSError:
            return False
        logger.info("The renewed GitLab token is saved to %s now", self._tokens.path)
        return True

    # -- transport ---------------------------------------------------------

    def _call(
        self,
        config: GitlabRepoConfig,
        token: str,
        method: str,
        path: str,
        body: Optional[dict] = None,
        send_before: Optional[float] = None,
    ) -> _Answer:
        """One request, never repeated or redirected.

        Raises :class:`_Later` when there is no answer, and its subclass
        :class:`_Unclear` when GitLab may have got the renewal. ``send_before``
        is for that one: after this moment it is not sent any more."""
        renewal = send_before is not None
        gate = gate_for(config.base_url, config.requests_per_second)
        try:
            ticket = gate.acquire()
        except GitlabRateLimited:
            raise _Later("GitLab's rate limit was reached") from None
        status, headers = None, {}
        # The stores' own client, for its proxy and certificate settings.
        api = _GitlabApi(config.base_url, timeout=REQUEST_TIMEOUT_SECONDS)
        try:
            faults.gate_sync(
                "gitlab", f"{method} request", requests.exceptions.ConnectionError
            )
            # Only now: waiting for a turn above may have taken a while.
            if send_before is not None and (
                self.stopping or time.monotonic() > send_before
            ):
                raise _Later("the renewal was postponed")
            with api.session.request(
                method,
                f"{config.base_url}/api/v4{path}",
                headers={"PRIVATE-TOKEN": token},
                json=body,
                timeout=REQUEST_TIMEOUT_SECONDS,
                verify=api.ssl_verify,
                allow_redirects=False,
            ) as response:
                status, headers = response.status_code, dict(response.headers)
                text = response.text
                try:
                    data = response.json()
                except ValueError:
                    data = None
        except requests.exceptions.RequestException as ex:
            # Only the type: the text could quote the token or a proxy password.
            what = f"no answer from GitLab ({type(ex).__name__})"
            if isinstance(ex, requests.exceptions.SSLError):
                what += "; for a private certificate authority set REQUESTS_CA_BUNDLE"
            raise (_Unclear if renewal else _Later)(what) from None
        finally:
            api.session.close()
            limited = gate.finish(ticket, status, headers)
        if limited is not None:
            raise _Later("GitLab's rate limit was reached")
        return _Answer(status, data, text)


def _project(config: GitlabRepoConfig) -> str:
    return f"/projects/{quote(config.repo, safe='')}"


def _names(group: List[GitlabRepoConfig]) -> str:
    return ", ".join(dict.fromkeys(f"{c.repo}@{c.branch}" for c in group))


def _message(answer: _Answer) -> str:
    data = answer.data
    return str(data.get("message") or data) if isinstance(data, dict) else answer.text


def _new_token(config: GitlabRepoConfig) -> str:
    return (
        "Create a new token with the api scope in GitLab "
        f"({config.base_url}/-/user_settings/personal_access_tokens), put it in the "
        "config as access_token and restart; it takes priority over a stored one"
    )


def _not_stored(info: _Info, problem: str) -> str:
    return (
        f"it expires on {info.expires} and is not renewed automatically, because "
        f"the new token could not be kept: {problem}"
    )


class GitlabTokenWorker:
    """Checks the tokens right away and then daily, next to the server."""

    def __init__(self, rotator: GitlabTokenRotator):
        self._rotator = rotator
        self._task: Optional[asyncio.Task] = None
        self._busy: Optional[asyncio.Future] = None

    async def first_look(self) -> None:
        """Report problems before the stores are opened, which a token that is
        no longer valid may make impossible. Renews nothing: until the server
        handles its stop signals, one could end it half-way."""
        look = self._in_thread(lambda: self._rotator.check(renew=False))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(look, FIRST_LOOK_SECONDS)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run(), name="gitlab-token-rotation")

    def admit_no_more(self) -> None:
        """For the moment the shutdown is asked for, so that a renewal already
        sent has all of the shutdown to finish."""
        self._rotator.stopping = True

    async def finish(self) -> None:
        """The last thing before the process ends: wait for a renewal that
        outlasted the shutdown. Its answer holds the only copy of the new token,
        so giving up on it, however late it is, could only lose that token."""
        if self._rotator.renewing:
            logger.warning(
                "GitLab is still renewing an access token; waiting for the new one. "
                "Ending VulquantaFS now would lose it"
            )
        await self.stop()

    async def stop(self) -> None:
        """Start nothing new, and let a renewal that is going on finish."""
        self.admit_no_more()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._busy is not None and not self._busy.done():
            await asyncio.wait({self._busy})
        await self._in_thread(self._rotator.save_pending)

    async def _in_thread(self, work: Callable[[], Any]) -> Any:
        # Shielded: a thread cannot be cancelled, and ``stop`` waits for it.
        self._busy = asyncio.get_running_loop().run_in_executor(None, work)
        return await asyncio.shield(self._busy)

    async def run(self) -> None:
        while True:
            left = await self._in_thread(self._rotator.check)
            until = time.monotonic() + left
            while (left := until - time.monotonic()) > 0:
                if await self._in_thread(self._rotator.save_pending):
                    await asyncio.sleep(left)
                else:
                    await asyncio.sleep(min(left, SAVE_RETRY_SECONDS))
