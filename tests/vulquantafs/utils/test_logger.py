"""Logging must never hold the event loop: the console handler's write
happens on a listener thread now, and a ``logger.*`` call only puts a
record on a queue.
"""

import logging
import logging.handlers
import time

import pytest

from vulquantafs.utils.logger import setup_logging


@pytest.fixture
def routed():
    setup_logging()
    yield


def test_setup_logging_installs_a_queue_handler(routed):
    handlers = logging.getLogger().handlers
    assert any(isinstance(h, logging.handlers.QueueHandler) for h in handlers)


def test_setup_logging_is_idempotent(routed):
    setup_logging()
    setup_logging()
    handlers = logging.getLogger().handlers
    assert sum(isinstance(h, logging.handlers.QueueHandler) for h in handlers) == 1


async def test_a_record_put_on_the_queue_does_not_block_the_caller(routed):
    started = time.monotonic()
    logging.getLogger("test.quiet").info("returns immediately")
    assert time.monotonic() - started < 0.5


class TestBoundedQueue:
    """The buffer is finite: a console that stops draining must cost
    records, never memory.

    In the FileZilla test the queue was unbounded, so when the container's
    log writer stalled the process kept buffering every line of a ten
    thousand file upload. The host ran out of memory and stopped serving
    SFTP for close to two hours, then resumed once the buffer drained.
    """

    def build(self, maxsize):
        import queue

        from vulquantafs.utils.logger import _BoundedQueueHandler, _DropCounter

        records: "queue.Queue[logging.LogRecord]" = queue.Queue(maxsize=maxsize)
        drops = _DropCounter()
        return records, drops, _BoundedQueueHandler(records, drops)

    def record(self, message="x"):
        return logging.LogRecord("test", logging.INFO, __file__, 1, message, (), None)

    def test_a_full_queue_drops_instead_of_blocking(self):
        import queue

        records, drops, handler = self.build(maxsize=1)
        handler.enqueue(self.record("first"))

        # Would hang for as long as the writer is stuck if it blocked.
        with pytest.raises(queue.Full):
            records.put_nowait(self.record("sentinel"))

        handler.enqueue(self.record("second"))

        assert records.qsize() == 1
        assert drops.pending == 1

    def test_the_queue_never_grows_beyond_its_limit(self):
        records, _, handler = self.build(maxsize=8)

        for index in range(1_000):
            handler.enqueue(self.record(f"line {index}"))

        assert records.qsize() == 8

    def test_a_dropped_record_is_reported_on_the_next_one_that_fits(self, caplog):
        records, drops, handler = self.build(maxsize=2)
        handler.enqueue(self.record("fills the queue"))
        handler.enqueue(self.record("fills the queue too"))
        for _ in range(5):
            handler.enqueue(self.record("dropped"))
        assert drops.pending == 5

        # The writer catches up, freeing room for a record and its summary.
        records.get_nowait()
        records.get_nowait()
        handler.enqueue(self.record("fits again"))

        assert records.get_nowait().getMessage() == "fits again"
        summary = records.get_nowait()
        assert summary.levelno == logging.WARNING
        assert "5 log records were dropped" in summary.getMessage()

    def test_the_count_survives_a_summary_that_does_not_fit(self):
        records, drops, handler = self.build(maxsize=1)
        handler.enqueue(self.record("fills the queue"))
        for _ in range(3):
            handler.enqueue(self.record("dropped"))

        # No room for the summary either: the count must not be lost.
        records.get_nowait()
        handler.queue.put_nowait(self.record("a real record won the race"))
        handler.enqueue(self.record("dropped again"))

        assert drops.pending == 4

    def test_a_configured_buffer_is_finite(self, routed):
        from vulquantafs.utils.logger import MAX_QUEUED_RECORDS

        assert MAX_QUEUED_RECORDS > 0
        handler = next(
            h
            for h in logging.getLogger().handlers
            if isinstance(h, logging.handlers.QueueHandler)
        )
        assert getattr(handler.queue, "maxsize") == MAX_QUEUED_RECORDS


class TestSecretsNeverReachTheConsole:
    """A credential in a log line is a leak that outlives the process.

    The console is read by whoever opens `docker logs`, and it is what an
    operator pastes into a bug report; the writer thread scrubs each line
    before it is written, traceback included.
    """

    def test_the_console_handler_formats_through_the_scrubber(self, routed):
        from vulquantafs.utils import logger as logger_module
        from vulquantafs.utils.redaction import ScrubbingFormatter

        listener = logger_module._listener
        assert listener is not None
        formatters = [handler.formatter for handler in listener.handlers]

        assert any(
            isinstance(formatter, ScrubbingFormatter) for formatter in formatters
        )

    def test_a_proxy_password_is_masked_on_the_way_out(self, routed):
        from vulquantafs.utils import logger as logger_module

        listener = logger_module._listener
        assert listener is not None
        handler = listener.handlers[0]
        record = logging.LogRecord(
            "test",
            logging.INFO,
            __file__,
            1,
            "tunnel %s failed",
            ("socks5://alice:hunter2@proxy.example:1080",),
            None,
        )
        # What the listener does before it writes: filters, then format.
        for filter_ in handler.filters:
            logging.Filterer.filter(handler, record)

        assert "hunter2" not in handler.format(record)
