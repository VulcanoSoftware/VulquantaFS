"""The periodic metadata heal worker."""

import asyncio
import logging
from types import SimpleNamespace

from vulquantafs.core.metadata_healing import (
    STALE_WARN_AFTER_CYCLES,
    STALE_WARN_EVERY_CYCLES,
    MetadataHealWorker,
)


class FakeClient:
    metadata_api: SimpleNamespace | None

    def __init__(self, stale=(), heal_error=None, with_metadata_api=True):
        self.heal_calls = 0
        self._heal_error = heal_error
        if with_metadata_api:
            self.metadata_api = SimpleNamespace(
                heal=self._heal, stale_stores=lambda: list(stale)
            )
        else:
            self.metadata_api = None

    async def _heal(self):
        self.heal_calls += 1
        if self._heal_error is not None:
            raise self._heal_error


class Clients(dict):
    """The real registry is a dict of name -> client."""


class TestMetadataHealWorker:
    async def test_run_once_heals_every_file_system(self):
        clients = Clients(
            {
                "fs1": FakeClient(stale=["mirror-a"]),
                "fs2": FakeClient(),
            }
        )
        worker = MetadataHealWorker(clients)

        report = await worker.run_once()

        assert report == {"fs1": 1, "fs2": 0}
        assert clients["fs1"].heal_calls == 1
        assert clients["fs2"].heal_calls == 1

    async def test_a_failing_heal_is_reported_not_raised(self):
        clients = Clients({"fs1": FakeClient(heal_error=RuntimeError("still down"))})
        worker = MetadataHealWorker(clients)

        report = await worker.run_once()

        assert report == {"fs1": 0}

    async def test_a_file_system_without_metadata_api_is_skipped(self):
        clients = Clients(
            {"fs0": FakeClient(with_metadata_api=False), "fs1": FakeClient()}
        )

        worker = MetadataHealWorker(clients)
        report = await worker.run_once()

        assert report == {"fs1": 0}

    async def test_start_runs_once_and_then_on_the_interval(self):
        clients = Clients({"fs1": FakeClient()})
        worker = MetadataHealWorker(clients, interval=0.01)
        worker.start()
        try:
            await asyncio.sleep(0.05)
        finally:
            await worker.stop()

        assert clients["fs1"].heal_calls >= 2
        assert worker._task is None

    async def test_stop_without_start_is_a_noop(self):
        worker = MetadataHealWorker(Clients())
        await worker.stop()

    def warns(self, caplog) -> list:
        return [r for r in caplog.records if "still await a re-sync" in r.message]

    async def test_a_persistently_stale_store_is_warned_about(self, caplog):
        """A mirror that every heal skips (a rate-limit cooldown that never
        lifts, a sync that keeps dying mid-flight) stays stale in silence:
        each skip is routine. The stall itself gets one warning, then a
        repeat at a slower cadence, until the store is back in sync."""
        clients = Clients({"fs1": FakeClient(stale=["mirror-a"])})
        worker = MetadataHealWorker(clients)

        with caplog.at_level(
            logging.WARNING, logger="vulquantafs.core.metadata_healing"
        ):
            for _ in range(STALE_WARN_AFTER_CYCLES - 1):
                await worker.run_once()
            assert self.warns(caplog) == []

            await worker.run_once()
            warns = self.warns(caplog)
            assert len(warns) == 1
            assert "mirror-a" in warns[0].message
            assert "fs1" in warns[0].message

            for _ in range(STALE_WARN_EVERY_CYCLES):
                await worker.run_once()
            assert len(self.warns(caplog)) == 2

    async def test_a_store_back_in_sync_resets_the_stale_warning(self, caplog):
        clients = Clients({"fs1": FakeClient(stale=["mirror-a"])})
        worker = MetadataHealWorker(clients)

        with caplog.at_level(
            logging.WARNING, logger="vulquantafs.core.metadata_healing"
        ):
            for _ in range(STALE_WARN_AFTER_CYCLES):
                await worker.run_once()
            assert len(self.warns(caplog)) == 1

            clients["fs1"].metadata_api = SimpleNamespace(
                heal=clients["fs1"]._heal, stale_stores=lambda: []
            )
            for _ in range(3):
                await worker.run_once()
            assert len(self.warns(caplog)) == 1

            # Stale again: the count restarts, so the warning waits for a
            # full stall instead of firing on the first cycle.
            clients["fs1"].metadata_api = SimpleNamespace(
                heal=clients["fs1"]._heal, stale_stores=lambda: ["mirror-a"]
            )
            for _ in range(STALE_WARN_AFTER_CYCLES - 1):
                await worker.run_once()
            assert len(self.warns(caplog)) == 1
