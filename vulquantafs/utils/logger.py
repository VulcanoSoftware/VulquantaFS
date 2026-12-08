import logging
import logging.handlers
import queue
import re
import threading

_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

# Credentials never belong in a log line, whatever library or handler
# wrote it. Two shapes cover the leaks seen in practice: a proxy url
# with its userinfo (``socks5://user:pass@host``) and a query parameter
# that carries a secret (``...?token=...``). The userinfo goes whole:
# a username is half of a credential, not something to keep.
_CREDENTIALLED_URL_USERINFO = re.compile(
    r"([a-z][a-z0-9+.-]*://)[^@/\s]+@", re.IGNORECASE
)
_QUERY_CREDENTIALS = re.compile(
    r"((?:access_)?token|password|api_key|secret)=([^&\s]+)", re.IGNORECASE
)

_lock = threading.Lock()
_installed = False


class SecretRedactingFilter(logging.Filter):
    """Strips credentials from every record's message before it is written.

    It sits on the queue handler every logger call goes through, so the
    redaction happens before the record is shared with any handler --
    and before the listener thread writes it anywhere."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _QUERY_CREDENTIALS.sub(r"\1=<redacted>", message)
        redacted = _CREDENTIALLED_URL_USERINFO.sub(r"\g<1><redacted>@", redacted)
        if redacted != message:
            record.msg, record.args = redacted, None
        return True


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
        queue_handler = logging.handlers.QueueHandler(records)
        queue_handler.addFilter(SecretRedactingFilter())
        root.addHandler(queue_handler)
        # One INFO line per 512 KiB chunk request: 80 000 lines in a day
        # of testing, burying every real message.
        for noisy in ("telethon.client.downloads", "telethon.client.uploads"):
            logging.getLogger(noisy).setLevel(max(level, logging.WARNING))
        _installed = True


setup_logging()
