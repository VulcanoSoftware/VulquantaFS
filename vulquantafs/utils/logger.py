import logging
import logging.handlers
import queue
import threading

_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

_lock = threading.Lock()
_installed = False

# How many log records may wait for the console writer at most. A record
# costs a few hundred bytes, so the buffer tops out in the low tens of
# megabytes -- nothing next to what an unbounded queue ate before it was
# bounded. Ten thousand records is well over twenty minutes of the
# heaviest observed traffic (a listing burst writes a few hundred lines
# per minute), so a reader that keeps up at all never loses a line.
QUEUE_LIMIT = 10_000


class BoundedQueueHandler(logging.handlers.QueueHandler):
    """A queue handler whose buffer cannot outgrow the process.

    The console write behind this queue can stall for a long time (a
    Docker Desktop volume, a ``docker logs`` reader that stopped), and a
    stalled writer thread cannot drain the queue. An unbounded buffer
    then turns the stall into a memory famine that stalls the whole
    server -- the watchdog's longest recorded freeze (688 s) happened on
    a 3.8 GiB host filling its RAM and swap this way. Dropping the
    oldest record is the honest trade: the alternative the queue was
    built to avoid -- waiting on the write in the caller's thread --
    would freeze the event loop instead.
    """

    def __init__(self, capacity: int = QUEUE_LIMIT):
        buffer: queue.Queue[logging.LogRecord] = queue.Queue(maxsize=capacity)
        super().__init__(buffer)
        # The concrete queue, typed tighter than ``QueueHandler.queue``:
        # the drop-oldest retry needs ``get_nowait``, which the
        # ``_QueueLike`` protocol the base class types its queue with
        # does not declare.
        self.buffer = buffer
        self.dropped = 0

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.buffer.put_nowait(record)
            return
        except queue.Full:
            pass
        # Make room by dropping the oldest buffered record, then retry.
        # Both steps tolerate a racing listener thread taking records.
        try:
            self.buffer.get_nowait()
            self.dropped += 1
        except queue.Empty:
            pass
        try:
            self.buffer.put_nowait(record)
        except queue.Full:
            self.dropped += 1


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
    """
    global _installed
    with _lock:
        if _installed:
            return
        records = BoundedQueueHandler()
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(format, datefmt))
        listener = logging.handlers.QueueListener(
            records.queue, handler, respect_handler_level=False
        )
        listener.start()
        root = logging.getLogger()
        # ``basicConfig`` would silently do nothing once any library has
        # configured the root logger; the queue handler has to be there.
        root.setLevel(level)
        root.addHandler(records)
        # One INFO line per 512 KiB chunk request: 80 000 lines in a day
        # of testing, burying every real message.
        for noisy in ("telethon.client.downloads", "telethon.client.uploads"):
            logging.getLogger(noisy).setLevel(max(level, logging.WARNING))
        _installed = True


setup_logging()
