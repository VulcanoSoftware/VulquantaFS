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


def _clean_eta(eta: Optional[str], field: str = "eta") -> Optional[str]:
    if eta is None or eta == "":
        return None
    try:
        parsed = datetime.fromisoformat(str(eta).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
    except ValueError:
        raise OutageError(f"{field} must be an ISO 8601 date and time") from None
    except OverflowError:  # year 1 / 9999 edges after the UTC conversion
        raise OutageError(f"{field} is outside the supported date range") from None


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


def _valid_scheduled(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("status") in STATUSES
        and entry.get("status") != OPERATIONAL
        and all(k in entry for k in ("message", "eta", "starts_at", "by"))
        and isinstance(entry.get("by"), str)
        and (entry.get("message") is None or isinstance(entry.get("message"), str))
        and isinstance(entry.get("starts_at"), str)
        and _valid_eta(entry.get("starts_at"))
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


# How often an administrator's change is staged again when an automatic
# transition lands while it is written.
STAGE_ATTEMPTS = 5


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
        # Outages set to begin later, per service: applied by the server at
        # their start, whether or not anyone has the page open.
        self._scheduled: Dict[str, Dict[str, Any]] = {}
        # Automatic transitions (a due start or ETA) change the state in
        # memory only; the ticker persists them outside the lock, so a
        # stalled disk never blocks a reader of the status. Every change
        # bumps _seq; a snapshot older than the last one written is dropped.
        self._dirty = False
        self._seq = 0
        self._saved_seq = 0
        self._save_lock = threading.Lock()
        # One administrator change at a time; _gen counts every in-memory
        # change, so a staged change can tell whether the state moved on
        # while it was being written.
        self._admin_lock = threading.Lock()
        self._gen = 0
        # While an administrator's change is being written, the ticker does
        # not snapshot: its snapshot would lack that change and could land
        # after it.
        self._staging = False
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
            scheduled = {
                s: v
                for s, v in dict(data.get("scheduled", {})).items()
                if s in self._services
            }
            if not all(_valid_scheduled(v) for v in scheduled.values()):
                raise ValueError("a scheduled outage record is incomplete")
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
        self._scheduled = scheduled

    def _snapshot(self) -> Dict[str, Any]:
        return json.loads(
            json.dumps(
                {
                    "current": self._current,
                    "incidents": self._incidents,
                    "revisions": self._revisions,
                    "scheduled": self._scheduled,
                }
            )
        )

    def _save(self) -> None:
        """Persist the state as it is now (under the lock: an administrator's
        change is durable before it is reported)."""
        self._seq += 1
        self._write(self._snapshot(), self._seq)
        self._dirty = False

    def _write(self, state: Dict[str, Any], seq: int) -> None:
        with self._save_lock:
            if seq <= self._saved_seq:
                return  # a newer state was written meanwhile
            self._write_file(state)
            self._saved_seq = seq

    def _write_file(self, state: Dict[str, Any]) -> None:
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
                json.dump(state, f)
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
        starts_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """``if_version`` is the ``version`` the caller saw; when given, a
        change made by someone else in between is refused, so a stale form
        never edits or resolves a newer incident.

        ``starts_at`` in the future schedules the change instead: the server
        applies it then (and ends it at ``eta``), with no page open. Any
        later change of the service replaces a pending schedule; restoring
        operational cancels it."""
        if service not in self._services:
            raise OutageError(f"unknown service {service!r}")
        if status not in STATUSES:
            raise OutageError(
                f"unknown status {status!r}; use one of {', '.join(STATUSES)}"
            )
        message, eta = _clean_message(message), _clean_eta(eta)
        start = _clean_eta(starts_at, "starts_at")
        now = _utc(self._clock())
        if start is not None and status == OPERATIONAL:
            raise OutageError(
                "a start time applies to an outage; restoring operational "
                "takes effect at once"
            )
        if start is not None and start <= now:
            start = None  # due already: it begins now
        if status != OPERATIONAL and eta is not None and eta <= (start or now):
            raise OutageError(
                "the estimated resolution must be in the future, after the "
                "start: the service returns to operational automatically then"
            )
        # Staged: the change is computed under the reader lock, written to
        # disk outside it (a stalled disk never blocks status readers), and
        # only then made visible -- the caller hears of success only once it
        # is durable, and a failed write changes nothing.
        written = False  # a staged state reached the disk but was not published
        with self._admin_lock:
            for _ in range(STAGE_ATTEMPTS):
                with self._lock:
                    self._expire_due()
                    current = self._version(service)
                    stale = if_version is not None and if_version != current
                if stale:
                    if written:
                        self._persist_live()
                    raise OutageConflict(
                        f"{service} was changed by someone else; reload and "
                        "try again"
                    )
                # Checked against this attempt's own time: a start that
                # passed meanwhile begins now, an end must still follow.
                now = _utc(self._clock())
                start_now = start if start is not None and start > now else None
                if (
                    status != OPERATIONAL
                    and eta is not None
                    and eta <= (start_now or now)
                ):
                    if written:
                        self._persist_live()
                    raise OutageError(
                        "the estimated resolution must be in the future, after "
                        "the start: the service returns to operational "
                        "automatically then"
                    )
                with self._lock:
                    # Later attempts hold to the version the first one saw:
                    # an automatic transition of this service in between is
                    # a change the administrator has not seen.
                    if_version = current
                    gen, dirty = self._gen, self._dirty
                    backup = self._state_copy()
                    try:
                        self._change(
                            service, status, actor, message, eta, start_now, now
                        )
                        staged = self._state_copy()
                        self._seq += 1
                        seq, snapshot = self._seq, self._snapshot()
                    finally:
                        self._restore(backup)
                        self._gen, self._dirty = gen, dirty
                    self._staging = True
                try:
                    self._write(snapshot, seq)
                except BaseException:
                    with self._lock:
                        self._staging = False
                    if written:
                        self._persist_live()
                    raise
                written = True
                with self._lock:
                    self._staging = False
                    if self._gen == gen:
                        # Exactly the state that was written: publish it,
                        # then let anything due meanwhile (its own ETA
                        # passing during the write) take effect.
                        self._restore(staged)
                        self._dirty = False
                        self._gen += 1
                        written = False
                        self._expire_due()
                        view = self._service_view(service)
                        break
                # An automatic transition came in between (the written file
                # is replaced by the next attempt or the ticker): stage again
                # on top of it, with a fresh timestamp.
            else:
                if written:
                    self._persist_live()
                raise OutageConflict(
                    f"{service} kept changing while the change was saved; "
                    "reload and try again"
                )
        if start is not None:
            logger.info(
                "Simulated %s of %s scheduled by %s to begin at %s%s",
                status,
                service,
                actor,
                start,
                f" and end at {eta}" if eta else "",
            )
        else:
            logger.info(
                "Simulated status of %s set to %s by %s", service, status, actor
            )
        return view

    def _persist_live(self) -> None:
        """Write the published state over a staged one that was abandoned,
        so a rejected change never takes effect after a restart (the disk
        wait outside the reader lock; on failure the ticker retries)."""
        with self._lock:
            self._seq += 1
            seq, state = self._seq, self._snapshot()
        try:
            self._write(state, seq)
            with self._lock:
                if self._seq == seq:
                    self._dirty = False
        except Exception as ex:  # noqa: BLE001 - retried by the ticker
            with self._lock:
                self._dirty = True
            logger.warning("Could not save the outage state (%s)", ex)

    def _state_copy(self) -> tuple:
        return (
            copy.deepcopy(self._current),
            copy.deepcopy(self._incidents),
            dict(self._revisions),
            copy.deepcopy(self._scheduled),
        )

    def _restore(self, state: tuple) -> None:
        self._current, self._incidents, self._revisions, self._scheduled = (
            copy.deepcopy(state[0]),
            copy.deepcopy(state[1]),
            dict(state[2]),
            copy.deepcopy(state[3]),
        )

    def _change(
        self,
        service: str,
        status: str,
        actor: str,
        message: Optional[str],
        eta: Optional[str],
        start: Optional[str],
        now: Any,
    ) -> None:
        """An administrator's change, in memory (under the lock)."""
        # Any change replaces a pending schedule of the service.
        self._scheduled.pop(service, None)
        if start is not None:
            self._schedule(service, status, actor, message, eta, start)
        else:
            self._apply(service, status, actor, message, eta, now, persist=False)
        self._dirty = True

    def _schedule(
        self,
        service: str,
        status: str,
        actor: str,
        message: Optional[str],
        eta: Optional[str],
        start: str,
    ) -> Dict[str, Any]:
        self._revisions[service] = self._revisions.get(service, 0) + 1
        self._scheduled[service] = {
            "status": status,
            "message": message,
            "eta": eta,
            "starts_at": start,
            "by": actor,
        }
        self._gen += 1
        return self._service_view(service)

    def _apply(
        self,
        service: str,
        status: str,
        actor: str,
        message: Optional[str],
        eta: Optional[str],
        now: Any,
        persist: bool = True,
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
        self._gen += 1
        if persist:
            self._save()
        else:
            self._dirty = True
        if persist or actor == self.AUTO_ACTOR or actor.endswith(" (scheduled)"):
            # An administrator's change is logged once it is durable.
            logger.info(
                "Simulated status of %s set to %s by %s", service, status, actor
            )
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
        pending = self._scheduled.get(service)
        scheduled = (
            {k: pending[k] for k in ("status", "message", "eta", "starts_at")}
            if pending is not None
            else None
        )
        if cur is None:
            return {
                "service": service,
                "status": OPERATIONAL,
                "message": None,
                "eta": None,
                "since": None,
                "scheduled": scheduled,
                "version": self._version(service),
            }
        return {
            "service": service,
            **{k: cur[k] for k in ("status", "message", "eta", "since", "updated_at")},
            "scheduled": scheduled,
            "version": self._version(service),
        }

    AUTO_ACTOR = "automatic (estimated resolution reached)"

    def _expire_due(self) -> None:
        """Start every scheduled outage that is due, and set every service
        whose estimated resolution has passed back to operational (under the
        lock, in memory: the ticker persists it). Cheap when nothing is due."""
        if not self._current and not self._scheduled:
            return
        now = _utc(self._clock())
        for service, pending in list(self._scheduled.items()):
            if pending["starts_at"] > now:
                continue
            # In time order: an incident whose ETA came before this start
            # ended then, so the scheduled one is a new incident, not an
            # update of the old one (after a restart both may be due).
            cur = self._current.get(service)
            if (
                cur is not None
                and cur.get("eta")
                and cur["eta"] <= pending["starts_at"]
            ):
                self._apply(
                    service,
                    OPERATIONAL,
                    self.AUTO_ACTOR,
                    None,
                    None,
                    cur["eta"],
                    persist=False,
                )
            self._scheduled.pop(service, None)
            if pending["eta"] is not None and pending["eta"] <= now:
                # The whole window passed (the server was not running): no
                # outage now. Record that the schedule was dropped.
                self._revisions[service] = self._revisions.get(service, 0) + 1
                self._dirty = True
                self._gen += 1
                logger.warning(
                    "Scheduled simulated %s of %s (%s to %s) passed while the "
                    "server was not running; it was not started",
                    pending["status"],
                    service,
                    pending["starts_at"],
                    pending["eta"],
                )
                continue
            self._apply(
                service,
                pending["status"],
                f"{pending['by']} (scheduled)",
                pending["message"],
                pending["eta"],
                now,
                persist=False,
            )
        for service, cur in list(self._current.items()):
            eta = cur.get("eta")
            if not eta or eta > now:
                continue
            self._apply(
                service, OPERATIONAL, self.AUTO_ACTOR, None, None, now, persist=False
            )

    def tick(self) -> None:
        """Start and end what is due now (the server calls this every second,
        so a scheduled outage begins on time with no page open and no call
        made)."""
        with self._lock:
            self._expire_due()
            if not self._dirty or self._staging:
                return
            # Even when the change reached memory through a reader, it is
            # written here, off the lock and off the event loop.
            self._seq += 1
            seq, state = self._seq, self._snapshot()
            self._dirty = False
        try:
            self._write(state, seq)
        except Exception as ex:  # noqa: BLE001 - tried again next second
            with self._lock:
                self._dirty = True
            logger.warning(
                "Could not save the outage state (%s); the change holds and "
                "is saved as soon as possible",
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
