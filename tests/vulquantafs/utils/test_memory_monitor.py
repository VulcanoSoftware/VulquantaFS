import logging

from vulquantafs.utils import memory_monitor
from vulquantafs.utils.memory_monitor import MemoryMonitor, describe, top_types


def test_check_logs_the_size_and_dumps_once_per_step(monkeypatch, caplog):
    sizes = iter([100.0, 1500.0, 1600.0, 2100.0])
    monkeypatch.setattr(memory_monitor, "resident_mb", lambda: next(sizes))
    monitor = MemoryMonitor(dump_threshold_mb=1000, dump_step_mb=500)

    with caplog.at_level(logging.INFO):
        for _ in range(4):
            monitor.check()

    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    dumps = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(infos) == 4
    assert len(dumps) == 2  # at 1500 and again once past 2000


def test_describe_names_the_biggest_types_and_the_caches():
    blob = [{i: i for i in range(50_000)} for _ in range(3)]
    text = describe(1234.0)
    assert "rss=1234 MiB" in text
    assert "dict" in text
    assert "message caches:" in text
    assert top_types(3)
    del blob


def test_a_failing_dump_does_not_stop_the_monitor(monkeypatch, caplog):
    monkeypatch.setattr(memory_monitor, "resident_mb", lambda: 5000.0)
    monkeypatch.setattr(
        memory_monitor, "describe", lambda rss: (_ for _ in ()).throw(RuntimeError)
    )
    MemoryMonitor(dump_threshold_mb=1).check()
    assert "Could not describe the memory use" in caplog.text


def test_tracing_starts_only_when_asked_and_not_at_start(monkeypatch):
    import tracemalloc

    monkeypatch.setattr(memory_monitor, "resident_mb", lambda: 100.0)
    monkeypatch.setenv("VULQUANTAFS_TRACEMALLOC", "1")
    monitor = MemoryMonitor(interval=3600)
    try:
        monitor.start()
        assert not tracemalloc.is_tracing()
        monitor.start_tracing()
        assert tracemalloc.is_tracing()
    finally:
        monitor.stop()
        tracemalloc.stop()

    monkeypatch.delenv("VULQUANTAFS_TRACEMALLOC")
    MemoryMonitor().start_tracing()
    assert not tracemalloc.is_tracing()


def test_describe_says_who_holds_a_large_buffer():
    import io

    class Holder:
        def __init__(self):
            self.buffer = io.BytesIO(bytes(3 * 1024 * 1024))

    holder = Holder()
    text = describe(1.0)
    assert "largest buffers" in text
    assert "BytesIO held by" in text
    del holder


def test_monitor_is_off_unless_the_environment_asks(monkeypatch):
    monkeypatch.setattr(memory_monitor, "resident_mb", lambda: 100.0)
    monkeypatch.delenv("VULQUANTAFS_MEMORY_MONITOR", raising=False)
    monkeypatch.delenv("VULQUANTAFS_TRACEMALLOC", raising=False)
    monitor = MemoryMonitor(interval=3600)
    monitor.start()
    assert monitor._thread is None

    monkeypatch.setenv("VULQUANTAFS_MEMORY_MONITOR", "1")
    monitor = MemoryMonitor(interval=3600)
    try:
        monitor.start()
        assert monitor._thread is not None
    finally:
        monitor.stop()


def test_a_bytesio_sharing_its_payload_is_measured_by_the_payload():
    import io

    payload = bytes(3 * 1024 * 1024)
    shared = io.BytesIO(payload)

    assert memory_monitor._buffer_size(shared) >= len(payload)
    assert shared.tell() == 0


def test_a_closed_bytesio_does_not_break_the_description():
    """A closed BytesIO raised ValueError and the whole description of the
    memory use was lost (four times in one real run)."""
    import io

    from vulquantafs.utils.memory_monitor import _buffer_size

    buf = io.BytesIO(b"x" * 10)
    buf.close()
    assert _buffer_size(buf) == 0
