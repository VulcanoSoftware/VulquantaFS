"""Simulated service statuses and their incident history.

Administrators can *simulate* an outage or maintenance window for a service
(Telegram, Discord, GitHub, GitLab) so the status information VulquantaFS
publishes can be tested end to end.  This module is a plain state store: it
imports nothing from the backends and holds no client, so no simulated state
can ever touch a real connection.  Every public status carries
``"simulated": true`` to keep it apart from any real availability detection.

State and history live in a JSON file (atomically replaced) so they survive a
restart.  Adding a service is one entry in :data:`SERVICES`.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

SERVICES = ("telegram", "discord", "github", "gitlab")
OPERATIONAL = "operational"
STATUSES = (OPERATIONAL, "degraded", "partial_outage", "major_outage", "maintenance")
MAX_MESSAGE_CHARS = 500
MAX_HISTORY = 500


class OutageError(ValueError):
    """An invalid service, status, message or ETA."""


class OutageConflict(OutageError):
    """The status changed since the administrator loaded it."""


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _clean_message(message: Optional[str]) -> Optional[str]:
    if message is None:
        return None
    if not isinstance(message, str):
        raise OutageError("message must be text")
    message = "".join(c for c in message if c == "\n" or c.isprintable()).strip()
    if len(message) > MAX_MESSAGE_CHARS:
        raise OutageError(f"message is longer than {MAX_MESSAGE_CHARS} characters")
    return message or None


def _clean_eta(eta: Optional[str]) -> Optional[str]:
    if eta is None or eta == "":
        return None
    try:
        parsed = datetime.fromisoformat(str(eta).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
    except ValueError:
        raise OutageError("eta must be an ISO 8601 date and time") from None
    except OverflowError:  # year 1 / 9999 edges after the UTC conversion
        raise OutageError("eta is outside the supported date range") from None


def _valid_incident(incident: Any) -> bool:
    """A persisted incident has every field the store reads."""
    return (
        isinstance(incident, dict)
        and isinstance(incident.get("id"), str)
        and isinstance(incident.get("service"), str)
        and isinstance(incident.get("started_at"), str)
        and "started_by" in incident
        and (
            "resolved_at" in incident
            and (
                incident["resolved_at"] is None
                or isinstance(incident["resolved_at"], str)
            )
        )
        and "resolved_by" in incident
        # Every incident the store writes has at least its opening update.
        and isinstance(incident.get("updates"), list)
        and len(incident["updates"]) > 0
        and all(
            isinstance(u, dict) and u.get("status") in STATUSES
            for u in incident["updates"]
        )
    )


def _valid_current(entry: Any) -> bool:
    """A persisted current status has every field the public view reads."""
    return (
        isinstance(entry, dict)
        and entry.get("status") in STATUSES
        and all(k in entry for k in ("message", "eta", "since", "updated_at"))
        and _valid_eta(entry.get("eta"))
    )


def _valid_eta(eta: Any) -> bool:
    """``None`` or a timestamp as this store writes it (normalized UTC), so
    the automatic resolution can compare it."""
    if eta is None:
        return True
    if not isinstance(eta, str):
        return False
    try:
        return _clean_eta(eta) == eta
    except OutageError:
        return False


def _fsync_dir(directory: str) -> None:
    """Make a rename or a new entry in ``directory`` durable, best effort.

    The change itself already happened, so a failure is reported, never
    rolled back: memory and disk agree, only crash safety is uncertain.
    """
    if os.name == "nt":
        return  # directories cannot be synced on Windows
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError as ex:
        logger.warning("Could not open %s to sync it (%s)", directory, ex)
        return
    try:
        os.fsync(fd)
    except OSError as ex:
        logger.warning(
            "Could not sync %s (%s); the last outage change may not survive " "a crash",
            directory,
            ex,
        )
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class OutageStore:
    def __init__(
        self,
        path: Optional[str] = None,
        services: tuple[str, ...] = SERVICES,
        clock: Callable[[], float] = lambda: datetime.now(timezone.utc).timestamp(),
    ) -> None:
        self._path = path
        self._services = services
        self._clock = clock
        self._lock = threading.Lock()
        self._current: Dict[str, Dict[str, Any]] = {}
        self._incidents: List[Dict[str, Any]] = []
        # Counts every change per service; kept apart from the incident
        # history, which is trimmed, so a version never repeats.
        self._revisions: Dict[str, int] = {}
        # New for every process: a form loaded before a restart never
        # matches -- also when crash recovery restored an older file, whose
        # revisions a later change could otherwise issue again.
        self._epoch = uuid.uuid4().hex[:8]
        self._load()

    # -- persistence ---------------------------------------------------

    def _load(self) -> None:
        if not self._path or not os.path.exists(self._path):
            return
        try:
            with open(self._path, encoding="utf-8") as f:
                data = json.load(f)
            current = {
                s: v
                for s, v in dict(data.get("current", {})).items()
                if s in self._services
            }
            if not all(_valid_current(v) for v in current.values()):
                raise ValueError("a current status record is incomplete")
            revisions = {
                s: int(v)
                for s, v in dict(data.get("revisions", {})).items()
                if s in self._services and not isinstance(v, bool)
            }
            # A file written before revisions existed: an active service has
            # been changed at least once.
            for s in current:
                revisions[s] = max(revisions.get(s, 0), 1)
            incidents = list(data.get("incidents", []))
            for incident in incidents:
                if not _valid_incident(incident):
                    raise ValueError("an incident record is incomplete")
        except (OSError, ValueError, AttributeError, TypeError) as ex:
            # An unreadable file must not keep the server from starting; the
            # damaged copy is kept for inspection.
            logger.warning(
                "Outage state %s is unreadable (%s); starting empty", self._path, ex
            )
            try:
                os.replace(self._path, self._path + ".corrupt")
            except OSError:
                pass
            return
        self._current, self._incidents = current, incidents
        self._revisions = revisions

    def _save(self) -> None:
        if not self._path:
            return
        directory = os.path.dirname(self._path) or "."
        if not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
            # The new directory's own entry must be durable too.
            _fsync_dir(os.path.dirname(os.path.abspath(directory)))
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".outage-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "current": self._current,
                        "incidents": self._incidents,
                        "revisions": self._revisions,
                    },
                    f,
                )
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._path)
            # Make the rename itself durable before the change is reported.
            _fsync_dir(directory)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # -- changes ------------------------------------------------------------

    def set_status(
        self,
        service: str,
        status: str,
        actor: str,
        message: Optional[str] = None,
        eta: Optional[str] = None,
        if_version: Optional[str] = None,
    ) -> Dict[str, Any]:
        """``if_version`` is the ``version`` the caller saw; when given, a
        change made by someone else in between is refused, so a stale form
        never edits or resolves a newer incident."""
        if service not in self._services:
            raise OutageError(f"unknown service {service!r}")
        if status not in STATUSES:
            raise OutageError(
                f"unknown status {status!r}; use one of {', '.join(STATUSES)}"
            )
        message, eta = _clean_message(message), _clean_eta(eta)
        now = _utc(self._clock())
        if status != OPERATIONAL and eta is not None and eta <= now:
            raise OutageError(
                "the estimated resolution must be in the future: the service "
                "returns to operational automatically at that time"
            )
        with self._lock:
            self._expire_due()
            if if_version is not None and if_version != self._version(service):
                raise OutageConflict(
                    f"{service} was changed by someone else; reload and try again"
                )
            # Published state changes only once it is saved: on a failed save
            # both containers go back to what they were.
            backup = (
                copy.deepcopy(self._current),
                copy.deepcopy(self._incidents),
                dict(self._revisions),
            )
            try:
                return self._apply(service, status, actor, message, eta, now)
            except BaseException:
                self._current, self._incidents, self._revisions = backup
                raise

    def _apply(
        self,
        service: str,
        status: str,
        actor: str,
        message: Optional[str],
        eta: Optional[str],
        now: Any,
    ) -> Dict[str, Any]:
        self._revisions[service] = self._revisions.get(service, 0) + 1
        previous = self._current.get(service)
        was_active = previous is not None and previous["status"] != OPERATIONAL
        incident = self._open_incident(service)
        if status == OPERATIONAL:
            self._current.pop(service, None)
            if incident is not None:
                incident["resolved_at"], incident["resolved_by"] = now, actor
                incident["updates"].append(
                    {"at": now, "by": actor, "status": status, "message": message}
                )
        else:
            if not was_active or incident is None:
                incident = {
                    "id": uuid.uuid4().hex[:12],
                    "service": service,
                    "started_at": now,
                    "started_by": actor,
                    "resolved_at": None,
                    "resolved_by": None,
                    "updates": [],
                }
                self._incidents.append(incident)
                self._trim_history()
            incident["updates"].append(
                {
                    "at": now,
                    "by": actor,
                    "status": status,
                    "message": message,
                    "eta": eta,
                }
            )
            self._current[service] = {
                "status": status,
                "message": message,
                "eta": eta,
                "since": incident["started_at"],
                "updated_at": now,
                "incident": incident["id"],
            }
        self._save()
        logger.info("Simulated status of %s set to %s by %s", service, status, actor)
        return self._service_view(service)

    def _trim_history(self) -> None:
        """Drop the oldest *resolved* incidents beyond MAX_HISTORY; an open
        incident is kept so a later update or resolution still finds it."""
        excess = len(self._incidents) - MAX_HISTORY
        if excess <= 0:
            return
        kept = []
        for incident in self._incidents:
            if excess > 0 and incident.get("resolved_at") is not None:
                excess -= 1
                continue
            kept.append(incident)
        self._incidents = kept

    def _open_incident(self, service: str) -> Optional[Dict[str, Any]]:
        for incident in reversed(self._incidents):
            if incident["service"] == service and incident["resolved_at"] is None:
                return incident
        return None

    # -- views ----------------------------------------------------------------

    def _version(self, service: str) -> str:
        """Changes with every change of the service, resolutions included,
        and never repeats, so a stale form is always recognised."""
        revision = self._revisions.get(service, 0)
        # The epoch also on revision 0: a form from an earlier process never
        # matches, whatever state that process left behind.
        return f"{self._epoch}.{revision}"

    def _service_view(self, service: str) -> Dict[str, Any]:
        cur = self._current.get(service)
        if cur is None:
            return {
                "service": service,
                "status": OPERATIONAL,
                "message": None,
                "eta": None,
                "since": None,
                "version": self._version(service),
            }
        return {
            "service": service,
            **{k: cur[k] for k in ("status", "message", "eta", "since", "updated_at")},
            "version": self._version(service),
        }

    AUTO_ACTOR = "automatic (estimated resolution reached)"

    def _expire_due(self) -> None:
        """Set every service whose estimated resolution has passed back to
        operational (under the lock). Cheap when nothing is due."""
        if not self._current:
            return
        now = _utc(self._clock())
        for service, cur in list(self._current.items()):
            eta = cur.get("eta")
            if not eta or eta > now:
                continue
            backup = (
                copy.deepcopy(self._current),
                copy.deepcopy(self._incidents),
                dict(self._revisions),
            )
            try:
                self._apply(service, OPERATIONAL, self.AUTO_ACTOR, None, None, now)
            except Exception as ex:  # noqa: BLE001 - tried again on the next read
                self._current, self._incidents, self._revisions = backup
                logger.warning(
                    "Could not end the simulated outage of %s at its estimated "
                    "resolution (%s); trying again",
                    service,
                    ex,
                )

    def status_of(self, service: str) -> str:
        """The simulated status of one service (cheap; read on every call).
        An estimated resolution that has passed ends the outage here."""
        with self._lock:
            self._expire_due()
            cur = self._current.get(service)
            return cur["status"] if cur else OPERATIONAL

    def public(self) -> Dict[str, Any]:
        """What visitors see: no actors, no ids, nothing administrative."""
        with self._lock:
            self._expire_due()
            services = [self._service_view(s) for s in self._services]
        return {
            "simulated": True,
            "services": services,
            "active_incidents": [s for s in services if s["status"] != OPERATIONAL],
        }

    def history(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            self._expire_due()
            return json.loads(json.dumps(self._incidents[-limit:][::-1]))
