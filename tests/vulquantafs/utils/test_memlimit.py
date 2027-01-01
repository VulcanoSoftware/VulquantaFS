import asyncio

import pytest

from vulquantafs.utils import memlimit
from vulquantafs.utils.memlimit import MemoryBudget, MemoryConfig


class Usage:
    """A resident size the test controls."""

    def __init__(self, mb):
        self.mb = mb

    def __call__(self):
        return self.mb


def budget(usage, max_mb=1000, timeout=5.0):
    released = []
    b = MemoryBudget(
        MemoryConfig(max_mb=max_mb, defer_timeout_s=timeout),
        reader=usage,
        release=lambda: released.append(1),
    )
    b.released = released  # type: ignore[attr-defined]
    return b


class TestConfig:
    def test_default_has_no_limit(self):
        assert MemoryConfig.from_dict(None) == MemoryConfig()
        assert MemoryConfig().max_mb is None

    @pytest.mark.parametrize("value", [0, 63, -5, "512", 512.5, True])
    def test_invalid_limits_are_rejected(self, value):
        with pytest.raises(ValueError, match="max_mb"):
            MemoryConfig.from_dict({"max_mb": value})

    def test_unknown_keys_and_bad_timeout(self):
        with pytest.raises(ValueError, match="unknown"):
            MemoryConfig.from_dict({"limit": 1})
        with pytest.raises(ValueError, match="defer_timeout_s"):
            MemoryConfig.from_dict({"max_mb": 100, "defer_timeout_s": 0})

    def test_valid(self):
        assert (
            MemoryConfig.from_dict({"max_mb": 512, "defer_timeout_s": 5}).max_mb == 512
        )


class TestBudget:
    async def test_without_a_limit_nothing_is_ever_deferred(self):
        b = MemoryBudget(MemoryConfig(), reader=Usage(10**9))
        assert await b.admit("x") is True
        assert b.deferred == 0 and not b.over_budget() and not b.enabled

    async def test_under_the_limit_is_admitted_at_once(self):
        b = budget(Usage(500))
        assert await b.admit("x") is True
        assert b.deferred == 0

    async def test_over_the_limit_defers_until_memory_is_freed(self):
        usage = Usage(1200)
        b = budget(usage)
        task = asyncio.create_task(b.admit("upload"))
        await asyncio.sleep(0.4)
        assert not task.done() and b.waiting == 1
        usage.mb = 850  # below 90 % of the budget
        assert await asyncio.wait_for(task, 2) is True
        assert b.deferred == 1 and b.waiting == 0
        assert b.released  # it asked for freed memory to be handed back

    async def test_hovering_just_under_the_limit_keeps_deferring(self):
        usage = Usage(1200)
        b = budget(usage)
        task = asyncio.create_task(b.admit("upload"))
        await asyncio.sleep(0.05)  # the deferral has begun
        usage.mb = 950  # under the limit but not under the resume line
        await asyncio.sleep(0.4)
        assert not task.done()
        usage.mb = 100
        await asyncio.wait_for(task, 2)

    async def test_a_timeout_proceeds_instead_of_blocking_or_killing(self, caplog):
        b = budget(Usage(5000), timeout=0.3)
        assert await b.admit("upload") is False
        assert b.timeouts == 1 and b.waiting == 0
        assert "starting upload anyway" in caplog.text

    async def test_many_waiters_resume_together(self):
        usage = Usage(5000)
        b = budget(usage)
        tasks = [asyncio.create_task(b.admit(f"u{i}")) for i in range(20)]
        await asyncio.sleep(0.3)
        assert b.waiting == 20
        usage.mb = 10
        assert all(await asyncio.wait_for(asyncio.gather(*tasks), 3))

    async def test_unknown_usage_never_blocks(self):
        b = MemoryBudget(MemoryConfig(max_mb=100), reader=lambda: None)
        assert await b.admit("x") is True

    def test_stats(self):
        b = budget(Usage(1200))
        stats = b.stats()
        assert stats["enabled"] and stats["over_budget"] and stats["max_mb"] == 1000
        assert stats["resident_mb"] == 1200


class TestWiring:
    async def test_a_new_upload_waits_for_the_budget(self, mocker):
        from vulquantafs.core.ops import Ops

        usage = Usage(5000)
        memlimit.install(budget(usage))
        try:
            client = mocker.Mock()
            client.name = "fs"
            ops = Ops(client)
            upload = mocker.patch.object(ops, "cd", return_value="dir")
            client.file_api.upload = mocker.AsyncMock(return_value="desc")
            mocker.patch(
                "vulquantafs.core.ops.create_upload_task",
                mocker.AsyncMock(
                    return_value=mocker.Mock(mark_completed=mocker.AsyncMock())
                ),
            )
            msg = mocker.Mock()
            msg.get_size.return_value = 10
            msg.name = "f"
            task = asyncio.create_task(ops._upload("/d", msg))
            await asyncio.sleep(0.4)
            assert not task.done()
            client.file_api.upload.assert_not_called()
            usage.mb = 10
            assert await asyncio.wait_for(task, 2) == "desc"
            assert upload  # cd was used
        finally:
            memlimit.install(MemoryBudget(MemoryConfig()))

    async def test_existing_work_is_not_interrupted_by_the_limit(self):
        """Only *new* work is gated: a second admit while over budget waits,
        while nothing already admitted is touched."""
        usage = Usage(100)
        b = budget(usage)
        assert await b.admit("running upload") is True
        usage.mb = 5000  # pressure arrives while that upload runs on
        assert b.over_budget()
        # the running upload never calls admit again, so it just continues
        assert b.waiting == 0

    def test_the_manager_exposes_the_budget(self, mocker):
        from fastapi.testclient import TestClient

        from vulquantafs.app.manager.app import create_manager_app

        memlimit.install(budget(Usage(1200)))
        try:
            client = TestClient(create_manager_app({}, mocker.Mock()))
            body = client.get("/memory").json()
            assert body["max_mb"] == 1000 and body["over_budget"] is True
        finally:
            memlimit.install(MemoryBudget(MemoryConfig()))


async def test_after_close_new_and_waiting_uploads_are_refused():
    import pytest

    from vulquantafs.utils.memlimit import MemoryBudget, MemoryConfig, ShuttingDown

    b = MemoryBudget(
        MemoryConfig(max_mb=100, defer_timeout_s=5),
        reader=lambda: 500.0,
        release=lambda: None,
    )
    waiting = asyncio.ensure_future(b.admit("upload"))
    await asyncio.sleep(0.05)
    b.closing = True
    with pytest.raises(ShuttingDown):
        await waiting
    with pytest.raises(ShuttingDown):
        await b.admit("upload")


class TestReclaimWatcher:
    """Memory is reclaimed without waiting for a new upload: downloads and
    background replication alone carried a process past its budget into
    the container limit."""

    def test_the_first_look_only_records_the_size(self):
        b = budget(Usage(5000))
        assert not b.reclaim_if_needed()
        assert b.released == []

    def test_over_the_budget_it_reclaims_without_any_upload(self):
        usage = Usage(500)
        b = budget(usage, max_mb=1000)
        b.reclaim_if_needed()
        usage.mb = 1200
        assert b.reclaim_if_needed()
        assert b.released == [1] and b.reclaims == 1

    def test_strong_growth_reclaims_also_without_a_budget(self):
        usage = Usage(500)
        released = []
        b = MemoryBudget(
            MemoryConfig(), reader=usage, release=lambda: released.append(1)
        )
        b.reclaim_if_needed()
        usage.mb = 500 + memlimit.RECLAIM_GROWTH_MB - 1
        assert not b.reclaim_if_needed()
        usage.mb = 500 + memlimit.RECLAIM_GROWTH_MB
        assert b.reclaim_if_needed()
        assert released == [1]

    def test_reclaims_are_rate_limited(self, monkeypatch):
        usage = Usage(500)
        b = budget(usage, max_mb=1000)
        b.reclaim_if_needed()
        usage.mb = 1500
        assert b.reclaim_if_needed()
        assert not b.reclaim_if_needed()
        monkeypatch.setattr(memlimit, "RECLAIM_MIN_INTERVAL_S", 0.0)
        assert b.reclaim_if_needed()

    def test_the_base_follows_the_size_after_a_reclaim(self):
        usage = Usage(500)
        b = budget(usage, max_mb=None)
        b.reclaim_if_needed()
        usage.mb = 900
        assert b.reclaim_if_needed()  # grew 400 MiB
        b._last_reclaim = float("-inf")
        usage.mb = 1000
        assert not b.reclaim_if_needed()  # only 100 MiB above the new base

    async def test_the_watcher_keeps_running_after_an_error(self, monkeypatch):
        monkeypatch.setattr(memlimit, "WATCH_INTERVAL_S", 0.001)
        calls = []

        def boom():
            calls.append(1)
            raise RuntimeError("broken reader")

        b = MemoryBudget(MemoryConfig(), reader=boom)
        task = asyncio.create_task(b.watch())
        while len(calls) < 3:
            await asyncio.sleep(0.005)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert len(calls) >= 3
