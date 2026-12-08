import logging
import logging.handlers
import queue
import threading

from vulquantafs.utils.redaction import ScrubbingFormatter, install_filter

_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

# How many records may wait for the writer thread. An upload of ten
# thousand files logs tens of thousands of lines; a console that stops
# draining (Docker Desktop on Windows/WSL2 does this during heavy writes)
# otherwise made the queue grow without end. Two gigabytes of buffered
# records is what a small host can afford before the kernel starts
# swapping, and a swapping host stops serving SFTP altogether.
MAX_QUEUED_RECORDS = 20_000

_lock = threading.Lock()
_installed = False
# The listener and its handler, kept so the wiring can be inspected and the
# writer shut down cleanly.
_listener: "logging.handlers.QueueListener | None" = None


class _DropCounter:
    """Counts the records dropped while the writer cannot keep up.

    Every drop is a line the operator will not see, so the count is not
    silent: the next record that does fit carries a warning naming how
    many were lost since the last one.
    """

    def __init__(self) -> None:
        self._dropped = 0
        self._lock = threading.Lock()

    def add(self) -> None:
        with self._lock:
            self._dropped += 1

    def take(self) -> int:
        with self._lock:
            dropped, self._dropped = self._dropped, 0
            return dropped

    def restore(self, dropped: int) -> None:
        with self._lock:
            self._dropped += dropped

    @property
    def pending(self) -> int:
        with self._lock:
            return self._dropped


class _BoundedQueueHandler(logging.handlers.QueueHandler):
    """Puts a record on the queue and drops it when the buffer is full.

    ``QueueHandler`` calls ``queue.put``, which is ``put_nowait`` for a
    ``SimpleQueue``; on a ``Queue`` with a ``maxsize`` it would block the
    caller -- the event loop -- until the writer caught up. Dropping is
    the only bounded answer, and the counter above makes it visible.
    """

    def __init__(
        self,
        records: "queue.Queue[logging.LogRecord]",
        drops: _DropCounter,
    ) -> None:
        super().__init__(records)
        self._drops = drops

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            self._drops.add()
            return
        # Room exists again, so the summary (which is small and rare) can
        # be queued behind the record that just fit.
        if not self._drops.pending:
            return
        dropped = self._drops.take()
        try:
            self.queue.put_nowait(_summary(dropped))
        except queue.Full:
            # Nothing was written, so the count is still owed to the reader.
            self._drops.restore(dropped)


def _summary(dropped: int) -> logging.LogRecord:
    return logging.LogRecord(
        name=__name__,
        level=logging.WARNING,
        pathname=__file__,
        lineno=0,
        msg=(
            "%d log records were dropped while the console could not keep up; "
            "the server kept serving requests"
        ),
        args=(dropped,),
        exc_info=None,
    )


def setup_logging(
    level: int = logging.INFO,
    format: str = _FORMAT,
    datefmt: str = _DATEFMT,
) -> None:
    """Route every log record through a background writer thread.

    A console handler writes where the process's stdout goes, and on a
    Docker Desktop (Windows/WSL2) volume that write can block for many
    seconds at a time. Every logger call runs on the event loop, so one
    slow write froze the whole server: every SFTP session, the HTTP API
    and the bot gateways at once, with nothing in the log over the stall.
    The queue put never blocks; the listener thread pays the write, and
    a stalled stream costs it buffer instead of the event loop.

    The buffer is finite on purpose. It has to be, because the alternative
    to losing records is holding all of them: at a few hundred lines per
    second a blocked console turned the queue into gigabytes of
    ``LogRecord`` objects, and the host spent the stall swapping rather
    than serving. Records that do not fit are dropped and counted, and the
    next line that does fit reports how many went missing.
    """
    global _installed, _listener
    with _lock:
        if _installed:
            return
        records: "queue.Queue[logging.LogRecord]" = queue.Queue(
            maxsize=MAX_QUEUED_RECORDS
        )
        handler = logging.StreamHandler()
        # Every record passes the scrubber first, so a password in an
        # exception message never reaches the console. The writer thread
        # pays for the regular expressions, not the event loop.
        handler.setFormatter(ScrubbingFormatter(format, datefmt))
        install_filter(handler)
        listener = logging.handlers.QueueListener(
            records, handler, respect_handler_level=False
        )
        listener.start()
        _listener = listener
        root = logging.getLogger()
        # ``basicConfig`` would silently do nothing once any library has
        # configured the root logger; the queue handler has to be there.
        root.setLevel(level)
        root.addHandler(_BoundedQueueHandler(records, _DropCounter()))
        # One INFO line per 512 KiB chunk request: 80 000 lines in a day
        # of testing, burying every real message.
        for noisy in ("telethon.client.downloads", "telethon.client.uploads"):
            logging.getLogger(noisy).setLevel(max(level, logging.WARNING))
        _installed = True


setup_logging()
