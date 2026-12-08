"""Logging must never hold the event loop: the console handler's write
happens on a listener thread now, and a ``logger.*`` call only puts a
record on a queue.
"""

import logging
import logging.handlers
import time

import pytest

from vulquantafs.utils.logger import QUEUE_LIMIT, BoundedQueueHandler, setup_logging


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


def test_setup_logging_bounds_the_console_queue(routed):
    handlers = [
        h for h in logging.getLogger().handlers if isinstance(h, BoundedQueueHandler)
    ]
    assert len(handlers) == 1


def _record(message: str) -> logging.LogRecord:
    return logging.LogRecord(
        "test.bounded", logging.INFO, __file__, 1, message, (), None
    )


class TestBoundedQueueHandler:
    def test_the_default_capacity_is_the_queue_limit(self):
        assert BoundedQueueHandler().buffer.maxsize == QUEUE_LIMIT

    def test_a_full_queue_drops_the_oldest_record_instead_of_growing(self):
        handler = BoundedQueueHandler(capacity=2)
        for i in range(5):
            handler.handle(_record(f"record {i}"))

        assert handler.buffer.qsize() == 2
        assert handler.dropped == 3
        # The newest records survive; the older ones were dropped.
        assert handler.buffer.get_nowait().getMessage() == "record 3"
        assert handler.buffer.get_nowait().getMessage() == "record 4"

    def test_a_full_queue_never_raises_and_always_keeps_the_new_record(self):
        handler = BoundedQueueHandler(capacity=1)
        for i in range(3):
            handler.handle(_record(f"record {i}"))

        assert handler.buffer.qsize() == 1
        assert handler.dropped == 2
        assert handler.buffer.get_nowait().getMessage() == "record 2"

    def test_draining_between_records_lets_the_queue_refill(self):
        handler = BoundedQueueHandler(capacity=2)
        for i in range(2):
            handler.handle(_record(f"record {i}"))
        handler.buffer.get_nowait()
        handler.handle(_record("record 2"))

        assert handler.buffer.qsize() == 2
        assert handler.dropped == 0
