"""Logging must never hold the event loop: the console handler's write
happens on a listener thread now, and a ``logger.*`` call only puts a
record on a queue.
"""

import logging
import logging.handlers
import time

import pytest

from vulquantafs.utils.logger import SecretRedactingFilter, setup_logging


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


def make_record(message: str) -> logging.LogRecord:
    return logging.LogRecord(
        "test.redact", logging.INFO, __file__, 1, message, (), None
    )


class TestSecretRedactingFilter:
    def test_a_proxied_url_loses_its_userinfo(self):
        record = make_record("connecting via socks5://user:pass@proxy.example:1080 now")

        SecretRedactingFilter().filter(record)

        assert (
            record.getMessage()
            == "connecting via socks5://<redacted>@proxy.example:1080 now"
        )

    def test_a_proxied_url_with_a_bare_username_loses_it_too(self):
        record = make_record("connecting via socks5://user@proxy.example:1080 now")

        SecretRedactingFilter().filter(record)

        assert (
            record.getMessage()
            == "connecting via socks5://<redacted>@proxy.example:1080 now"
        )

    def test_query_credentials_are_redacted(self):
        record = make_record(
            "GET https://host/p?token=abc123&password=hunter2&access_token=t&api_key=k"
        )

        SecretRedactingFilter().filter(record)

        assert "abc123" not in record.getMessage()
        assert "hunter2" not in record.getMessage()
        assert "token=<redacted>" in record.getMessage()

    def test_a_clean_message_is_left_alone(self):
        record = make_record("upload of /data/file.bin finished in 1.2s")

        SecretRedactingFilter().filter(record)

        assert record.getMessage() == "upload of /data/file.bin finished in 1.2s"

    def test_the_queue_handler_carries_the_filter(self, routed):
        handler = next(
            h
            for h in logging.getLogger().handlers
            if isinstance(h, logging.handlers.QueueHandler)
        )

        assert any(isinstance(f, SecretRedactingFilter) for f in handler.filters)
