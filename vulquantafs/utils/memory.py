"""Keep the process's memory honest, and expose it when it is not.

Two object-graph audits of a five-hour, ~16k-upload test run found no
reference leak: every cache is bounded, every per-upload object is
dropped, and the finished-task registries are pruned. Yet the resident
memory still climbed from 0.7 GiB to 3.6 GiB, in a curve that
decelerated and dipped -- the signature of the C allocator keeping
freed memory instead of handing it back to the OS, not of live
objects. CPython churns every upload's half-megabyte buffers through
dozens of executor threads, and glibc serves each thread from its own
arena that it rarely shrinks.

Three levers keep that in check. The start-up caps the number of
malloc arenas, so the executor threads share a few heaps instead of
one each; the watchdog's sampler periodically calls ``malloc_trim`` to
return the free ends of those heaps to the OS; and tracemalloc names
the top allocation sites if memory still grows. The boot object graph
is also frozen out of the cyclic GC (see :func:`freeze_boot_objects`),
so the growing metadata tree never drags the whole start-up heap
through a gen-2 collection.

tracemalloc no longer waits for the operator: when the resident memory
passes the tracemalloc trigger, the sampler starts it automatically and
every allocation from then on is attributed. Growth past the trigger
therefore lands in the log with its top allocation sites without
anyone setting an environment variable; ``VULQUANTAFS_TRACEMALLOC``
still forces tracing from boot for a whole-run picture. The trigger
rides under the memory gate (see :class:`MemoryGate`): a gate that
does its job stops the growth at 90% of the cap, so a trigger above
that line could never fire again -- exactly what the December runs
showed, where the process flattened out a few MiB under the cap and
the retention that put it there stayed unnamed.

Every lever here is safe to call anywhere and cheap enough to leave
on; each can be switched off through its environment variable for an
A/B run.
"""

import ctypes
import gc
import logging
import os
import time
import tracemalloc
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# ``mallopt`` parameters from malloc.h; the names are not exposed by
# ctypes, and the values are part of the glibc ABI.
M_ARENA_MAX = -8

# The allocator trims on this boundary only; below it the freed memory
# stays in the arenas waiting for the next upload, which is exactly
# where it is useful.
TRIM_LOG_MIB = 8.0

# The growth (in MiB of resident memory) and the minimum time between
# two tracemalloc diff reports. Comparing snapshots costs a walk over
# every live allocation, so the sampler thread does it rarely and only
# while the operator asked for it.
TRACEMALLOC_DIFF_MIB = 128.0
TRACEMALLOC_DIFF_INTERVAL_SECONDS = 1800.0
TRACEMALLOC_TOP_SITES = 10
TRACEMALLOC_FRAME_DEPTH = 25

# The resident memory at which tracing starts by itself when no memory
# gate is armed. The test runs grew past 3.5 GiB and died in swap-thrash
# with their allocations unattributed because the operator had not opted
# into tracemalloc; a trigger turns the next growth into a named culprit
# in the log. With a gate armed the effective trigger is the gate's
# pressure line instead (see :func:`_tracemalloc_trigger_mib`), because
# a working gate stops the growth below this number and the culprit
# would otherwise stay unnamed forever.
# ``VULQUANTAFS_TRACEMALLOC_TRIGGER_MIB`` overrides either way; "0"
# disables the trigger.
TRACEMALLOC_TRIGGER_MIB = 2048.0

# The resident memory at which the memory gate refuses new work, as a
# fraction of the cap. The gate exists to keep an upload storm from
# pushing the process into swap-thrash, which is where the test runs
# died; below the fraction the running uploads are left alone.
MEMORY_PRESSURE_FRACTION = 0.9

# While the gate is closed it re-runs a bounded relief pass -- one full
# collection plus one malloc trim -- at least this often, because a
# closed gate whose resident memory never drops turns one busy hour
# into a manual restart. The pass runs on the caller's context; its
# collection pause is the price of a real chance to reopen.
GATE_RELIEF_INTERVAL_SECONDS = 1800.0

# The gate's closed warning repeats at most once per this many seconds;
# every refusal in between only counts toward the next line's suppressed
# total. A client that marches through its whole queue against a closed
# gate used to write one warning per refused open -- tens of thousands
# of identical lines in one run.
GATE_WARNING_INTERVAL_SECONDS = 300.0

_libc: Optional[ctypes.CDLL] = None
_arena_cap_logged = False
_gc_frozen = False


def _glibc() -> Optional[ctypes.CDLL]:
    """The C library when its malloc exposes the tuning calls, else
    ``None`` (macOS, musl, or a stripped libc): every helper here
    degrades to a no-op there."""
    global _libc
    if _libc is None:
        if os.uname().sysname != "Linux":
            return None
        try:
            libc = ctypes.CDLL("libc.so.6")
            libc.malloc_trim.argtypes = [ctypes.c_size_t]
            libc.malloc_trim.restype = ctypes.c_int
            libc.mallopt.argtypes = [ctypes.c_int, ctypes.c_int]
            libc.mallopt.restype = ctypes.c_int
        except (OSError, AttributeError):
            return None
        _libc = libc
    return _libc


def _env_flag(name: str, default: str = "1") -> bool:
    return os.environ.get(name, default).strip().lower() not in ("0", "false", "no")


def configure_allocator() -> None:
    """Cap glibc's malloc arenas before the executor threads exist.

    Every arena is a heap glibc grows but rarely shrinks; with dozens
    of worker threads each churning half-megabyte upload buffers, the
    per-thread arenas fragment the resident memory exactly like the
    test runs showed. A small cap makes the threads share a few heaps,
    and ``malloc_trim`` (see the watchdog sampler) can then hand the
    freed ends of those back to the OS. ``VULQUANTAFS_MALLOC_ARENA_MAX``
    overrides the cap.
    """
    global _arena_cap_logged
    libc = _glibc()
    if libc is None or _arena_cap_logged:
        return
    try:
        arenas = int(os.environ.get("VULQUANTAFS_MALLOC_ARENA_MAX", "2").strip())
    except ValueError:
        arenas = 2
    arenas = max(1, arenas)
    try:
        libc.mallopt(M_ARENA_MAX, arenas)
    except Exception:
        return
    _arena_cap_logged = True
    logger.info("Capped glibc malloc arenas at %d (M_ARENA_MAX)", arenas)


def trim_malloc() -> bool:
    """One ``malloc_trim(0)``: consolidate the fastbins and return every
    arena's free top of heap to the OS. ``False`` where unsupported."""
    libc = _glibc()
    if libc is None:
        return False
    try:
        return libc.malloc_trim(0) == 1
    except Exception:
        return False


def trim_if_enabled() -> Optional[float]:
    """Trim when ``VULQUANTAFS_MALLOC_TRIM`` allows it, and answer how
    much resident memory the trim gave back (``None`` when the trim was
    skipped, unsupported, or released too little to report)."""
    if not _env_flag("VULQUANTAFS_MALLOC_TRIM"):
        return None
    before = _resident_mib()
    if before is None or not trim_malloc():
        return None
    released = before - (_resident_mib() or before)
    return released if released >= TRIM_LOG_MIB else 0.0


def _resident_mib() -> Optional[float]:
    """The process's resident memory in MiB, or ``None`` where unavailable."""
    try:
        with open("/proc/self/statm", "rb") as statm:
            fields = statm.read().split()
        return int(fields[1]) * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024)
    except (OSError, IndexError, ValueError):
        return None


def _cgroup_memory_limit_mib() -> Optional[float]:
    """The container's memory cap in MiB, when one is set.

    The same reading the start-up report makes: what the container may
    use matters more than what the host has, and it is what the docker
    limits the config generator writes come down to."""
    from vulquantafs.utils.startup_report import _cgroup_memory_limit

    limit = _cgroup_memory_limit()
    return None if limit is None else limit / (1024 * 1024)


class MemoryGate:
    """Refuses new work while the resident memory sits near its cap.

    The cap is the configured ``memory.max_mb``; without one it is the
    cgroup limit, so a deployment with docker limits is guarded by
    default and an explicit setting is never fought. With neither, the
    gate lets everything through. "New work" is a fresh upload or a
    fresh SFTP session; the uploads already running are not interrupted,
    because aborting them would leave more clients retrying into the
    same pressure than letting them finish.
    """

    def __init__(self, max_mb: Optional[int] = None):
        self._cap_mib = float(max_mb) if max_mb else _cgroup_memory_limit_mib()
        self._closed_since: Optional[float] = None
        self._last_relief = 0.0
        self._last_warning = -GATE_WARNING_INTERVAL_SECONDS
        self._suppressed_warnings = 0

    @property
    def cap_mib(self) -> Optional[float]:
        return self._cap_mib

    @property
    def pressure_mib(self) -> Optional[float]:
        """The resident memory from which the gate refuses."""
        if self._cap_mib is None:
            return None
        return self._cap_mib * MEMORY_PRESSURE_FRACTION

    def admit(self) -> bool:
        """Whether one more upload or session fits under the cap."""
        cap = self._cap_mib
        if cap is None:
            return True
        resident = _resident_mib()
        if resident is None:
            return True
        if resident < cap * MEMORY_PRESSURE_FRACTION:
            self._reopened(resident)
            return True
        self._refused(resident, cap)
        return False

    def _reopened(self, resident: float) -> None:
        if self._closed_since is None:
            return
        closed_for = time.monotonic() - self._closed_since
        self._closed_since = None
        self._suppressed_warnings = 0
        logger.info(
            "Memory gate reopened after %.0f s: %.0f MiB resident; new "
            "uploads and SFTP sessions are accepted again",
            closed_for,
            resident,
        )

    def _refused(self, resident: float, cap: float) -> None:
        now = time.monotonic()
        if self._closed_since is None:
            self._closed_since = now
            self._last_relief = now - GATE_RELIEF_INTERVAL_SECONDS
        if now - self._last_relief >= GATE_RELIEF_INTERVAL_SECONDS:
            self._relief_pass(resident, cap)
            self._last_relief = time.monotonic()
        if now - self._last_warning >= GATE_WARNING_INTERVAL_SECONDS:
            if self._suppressed_warnings:
                logger.warning(
                    "Memory gate closed: %.0f MiB resident of a %.0f MiB cap; "
                    "refusing new uploads and SFTP sessions until it drops "
                    "(%d refusals since the previous warning)",
                    resident,
                    cap,
                    self._suppressed_warnings,
                )
            else:
                logger.warning(
                    "Memory gate closed: %.0f MiB resident of a %.0f MiB cap; "
                    "refusing new uploads and SFTP sessions until it drops",
                    resident,
                    cap,
                )
            self._last_warning = now
            self._suppressed_warnings = 0
        else:
            self._suppressed_warnings += 1

    def _relief_pass(self, resident: float, cap: float) -> None:
        """One bounded attempt to make the gate reopenable again.

        A closed gate whose resident memory never drops used to be a
        restart: nothing in the process gave memory back on its own, so
        the gate stayed shut for the rest of the run and every upload
        behind it was refused. The pass runs a full collection and a
        malloc trim; what they free is exactly the memory the process
        can give back by itself, and freeing it may drop the resident
        reading below the pressure line so the gate reopens. When the
        pass frees nothing, that verdict is logged too -- it means the
        memory is live objects, and the tracemalloc diffs the sampler
        writes from the pressure line on (its trigger rides under this
        gate) are what name them."""
        collected = gc.collect()
        released = trim_if_enabled() or 0.0
        logger.warning(
            "Memory gate relief pass: gc.collect() collected %d object(s) "
            "and malloc_trim returned %.1f MiB; resident %.0f MiB of a "
            "%.0f MiB cap",
            collected,
            released,
            resident,
            cap,
        )


_memory_gate: Optional[MemoryGate] = None


def configure_memory_gate(max_mb: Optional[int]) -> MemoryGate:
    """Build the process-wide gate from the config; called once at boot."""
    global _memory_gate
    _memory_gate = MemoryGate(max_mb)
    gate = _memory_gate
    if gate.cap_mib is not None:
        logger.info(
            "Memory gate armed: new uploads and SFTP sessions are refused "
            "past %.0f MiB resident (cap %.0f MiB)",
            gate.pressure_mib,
            gate.cap_mib,
        )
    return gate


def memory_admits() -> bool:
    """Whether new work fits under the memory cap (always yes unconfigured)."""
    gate = _memory_gate
    return True if gate is None else gate.admit()


def freeze_boot_objects() -> None:
    """Move the start-up object graph out of every later GC scan.

    Boot reads the whole metadata tree, and that graph stays alive for
    the process's whole life -- but unless it is frozen, every gen-2
    collection walks it again and again, and the pause grows with the
    heap around it. ``gc.freeze`` moves the objects that are alive now
    into the permanent generation: reference counting still frees them
    when they die, only the cyclic collector stops visiting them. The
    one price is a cycle created during start-up that dies afterwards
    is never collected; on this workload the boot graph is permanent by
    design, so the trade is squarely in the freeze's favor.
    ``VULQUANTAFS_GC_FREEZE=0`` disables it for an A/B run.
    """
    global _gc_frozen
    if _gc_frozen or not _env_flag("VULQUANTAFS_GC_FREEZE"):
        return
    _gc_frozen = True
    gc.freeze()
    logger.info("Froze the start-up object graph; the cyclic GC will not walk it again")


def maybe_start_tracemalloc() -> bool:
    """Start tracemalloc when ``VULQUANTAFS_TRACEMALLOC`` asks for it.

    The diffs land in the log through :func:`log_tracemalloc_growth`,
    which the watchdog's sampler calls. Tracing costs time and memory
    on every allocation, so it stays off unless the operator is
    hunting a growth like the one that motivated this module; unlike
    the trim and the freeze it must be asked for explicitly.
    """
    if os.environ.get("VULQUANTAFS_TRACEMALLOC", "").strip().lower() not in (
        "1",
        "true",
        "yes",
    ):
        return False
    if not tracemalloc.is_tracing():
        tracemalloc.start(TRACEMALLOC_FRAME_DEPTH)
        logger.info(
            "tracemalloc started (VULQUANTAFS_TRACEMALLOC); allocation "
            "diffs will be logged when resident memory grows"
        )
    return True


_tracemalloc_state: Dict[str, Any] = {"snapshot": None, "rss": None, "next": 0.0}
_pressure_started = False


def _tracemalloc_trigger_mib() -> float:
    """The resident memory at which tracemalloc starts by itself.

    With a memory gate armed the trigger is the gate's pressure line
    (or the static trigger, whichever is lower): the gate stops the
    growth at 90% of the cap, so a trigger above that line is dead code
    on every deployment it protects -- the December run flattened out
    four MiB under the static trigger, the gate stayed shut for the
    rest of the day, and the retention that put it there was never
    named. From the pressure line on, the sampler traces and every
    further growth lands in the log with its top allocation sites.
    ``VULQUANTAFS_TRACEMALLOC_TRIGGER_MIB`` overrides; "0" disables.
    """
    env = os.environ.get("VULQUANTAFS_TRACEMALLOC_TRIGGER_MIB")
    if env is not None and env.strip():
        try:
            return float(env)
        except ValueError:
            pass
    gate = _memory_gate
    if gate is not None and gate.pressure_mib is not None:
        return min(TRACEMALLOC_TRIGGER_MIB, gate.pressure_mib)
    return TRACEMALLOC_TRIGGER_MIB


def ensure_tracemalloc_for_pressure(resident_mib: Optional[float]) -> None:
    """Start tracemalloc by itself once the resident memory is dangerous.

    Called from the watchdog's sampler with the resident memory it just
    read; the first allocation-diff report follows automatically, since
    :func:`log_tracemalloc_growth` takes its baseline on the next call.
    Tracing started here only attributes the allocations made after the
    trigger -- which is exactly the phase that killed the test runs:
    two audits had already cleared the caches by the time the process
    was at 2 GiB, and what grew from there was never named. The trigger
    comes from :func:`_tracemalloc_trigger_mib`, so it rides under an
    armed memory gate; ``VULQUANTAFS_TRACEMALLOC_TRIGGER_MIB`` overrides
    it, and "0" disables the trigger.
    """
    global _pressure_started
    if resident_mib is None or tracemalloc.is_tracing():
        return
    trigger = _tracemalloc_trigger_mib()
    if trigger <= 0 or resident_mib < trigger:
        return
    _pressure_started = True
    tracemalloc.start(TRACEMALLOC_FRAME_DEPTH)
    logger.warning(
        "Resident memory reached %.0f MiB (trigger %.0f MiB); tracemalloc "
        "started automatically and allocation diffs will be logged when "
        "the memory keeps growing",
        resident_mib,
        trigger,
    )


def log_tracemalloc_growth(resident_mib: Optional[float]) -> None:
    """Log the top allocation sites behind a large memory growth.

    Called from the watchdog's sampler with the resident memory it just
    read. The first call takes the baseline; when the resident memory
    has grown by :data:`TRACEMALLOC_DIFF_MIB` since a snapshot and the
    interval since the last report passed, the next snapshot's biggest
    new allocations are logged. The comparison walks every live
    allocation and can take seconds -- it runs on the sampler thread
    precisely so the event loop does not pay for it.
    """
    ensure_tracemalloc_for_pressure(resident_mib)
    if resident_mib is None or not tracemalloc.is_tracing():
        return
    state = _tracemalloc_state
    if state["snapshot"] is None or state["rss"] is None:
        state["snapshot"] = tracemalloc.take_snapshot()
        state["rss"] = resident_mib
        state["next"] = time.monotonic() + TRACEMALLOC_DIFF_INTERVAL_SECONDS
        return
    growth = resident_mib - state["rss"]
    if growth < TRACEMALLOC_DIFF_MIB or time.monotonic() < state["next"]:
        return
    state["next"] = time.monotonic() + TRACEMALLOC_DIFF_INTERVAL_SECONDS
    previous, state["snapshot"], state["rss"] = (
        state["snapshot"],
        tracemalloc.take_snapshot(),
        resident_mib,
    )
    top = state["snapshot"].compare_to(previous, "lineno")[:TRACEMALLOC_TOP_SITES]
    sites = "\n".join(f"  {site}" for site in top)
    logger.warning(
        "Resident memory grew by %.0f MiB since the previous snapshot; "
        "the top allocation sites of that growth:\n%s",
        growth,
        sites,
    )
