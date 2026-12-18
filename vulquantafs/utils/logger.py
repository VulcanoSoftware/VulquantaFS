import logging
import logging.handlers
import queue
import threading

_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

_lock = threading.Lock()
_installed = False
_listener: logging.handlers.QueueListener | None = None
_handler: logging.Handler | None = None
_queue_handler: logging.Handler | None = None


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
    global _installed, _listener, _handler, _queue_handler
    with _lock:
        if _installed:
            return
        # Unbounded: a stalled stdout may hold records far longer than a
        # bounded buffer survives, and losing them is the one outcome
        # worse than waiting.
        records: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(format, datefmt))
        listener = logging.handlers.QueueListener(
            records, handler, respect_handler_level=False
        )
        listener.start()
        root = logging.getLogger()
        # ``basicConfig`` would silently do nothing once any library has
        # configured the root logger; the queue handler has to be there.
        root.setLevel(level)
        _queue_handler = logging.handlers.QueueHandler(records)
        root.addHandler(_queue_handler)
        _listener, _handler = listener, handler
        # One INFO line per 512 KiB chunk request: 80 000 lines in a day
        # of testing, burying every real message.
        for noisy in ("telethon.client.downloads", "telethon.client.uploads"):
            logging.getLogger(noisy).setLevel(max(level, logging.WARNING))
        _installed = True


def flush_logging(timeout_s: float = 2.0) -> None:
    """Write every queued record out and switch to direct writing.

    The listener thread would otherwise lose the last lines (the shutdown
    report) when the process exits right after logging them.
    """
    global _listener, _queue_handler
    with _lock:
        if _listener is None or _handler is None:
            return
        # stop() drains the queue and joins the writer thread without a
        # timeout; if console I/O is stuck, give up after timeout_s.
        stopper = threading.Thread(target=_listener.stop, daemon=True)
        stopper.start()
        stopper.join(timeout_s)
        _listener = None
        root = logging.getLogger()
        if _queue_handler is not None:
            root.removeHandler(_queue_handler)
            _queue_handler = None
        root.addHandler(_handler)


setup_logging()
