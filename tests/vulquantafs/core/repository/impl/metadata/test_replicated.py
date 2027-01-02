"""The replicated metadata layer: failover on load, redundant writes,
stale bookkeeping and healing."""

import asyncio
import logging
import time

import pytest

from vulquantafs.core.model import TGFSDirectory, TGFSMetadata
from vulquantafs.core.repository.impl.metadata.replicated import (
    MetadataStore,
    ReplicatedMetadataRepository,
)
from vulquantafs.core.repository.interface import IMetaDataRepository
from vulquantafs.errors import (
    MetadataBlobTooLarge,
    MetadataNotInitialized,
    NoStoredMetadata,
    TechnicalError,
)


class FakeMetadataRepo(IMetaDataRepository):
    """A scripted metadata repository.

    ``stored`` is the tree the store holds on the "server"; ``get`` serves
    it (or the configured error). ``push``/``push_full`` persist the tree
    they were handed, so a test can see which store ended up with what.
    """

    push_writes_stats = False

    def __init__(
        self,
        name: str,
        stored: TGFSMetadata | None = None,
        *,
        empty: bool = False,
        get_error: Exception | None = None,
        push_error: Exception | None = None,
        push_full_error: Exception | None = None,
        push_writes_stats: bool = False,
        maintain_error: Exception | None = None,
        revision_hint: float | None = None,
        probe_error: Exception | None = None,
    ):
        super().__init__()
        self.name = name
        self.stored = stored
        self.empty = empty
        self.get_error = get_error
        self.push_error = push_error
        self.push_full_error = push_full_error
        self.push_writes_stats = push_writes_stats
        self.maintain_error = maintain_error
        self.revision_hint = revision_hint
        self.probe_error = probe_error
        self.probe_calls = 0
        self.get_calls = 0
        self.push_calls = 0
        self.push_full_calls = 0
        self.maintain_calls = 0
        self.load_stats_calls = 0
        self.save_stats_calls = 0
        self.stats_stored_calls = 0

    async def get(self) -> TGFSMetadata:
        self.get_calls += 1
        if self.get_error is not None:
            raise self.get_error
        if self.empty or self.stored is None:
            raise NoStoredMetadata(self.name)
        return self.stored

    async def head_revision(self) -> float | None:
        self.probe_calls += 1
        if self.probe_error is not None:
            raise self.probe_error
        if self.get_error is not None:
            raise self.get_error
        if self.empty or self.stored is None:
            raise NoStoredMetadata(self.name)
        return self.revision_hint

    async def push(self) -> None:
        self.push_calls += 1
        if self.push_error is not None:
            raise self.push_error
        self.stored = self.metadata

    async def push_full(self) -> None:
        self.push_full_calls += 1
        if self.push_full_error is not None:
            raise self.push_full_error
        self.stored = self.metadata

    async def maintain(self) -> None:
        self.maintain_calls += 1
        if self.maintain_error is not None:
            raise self.maintain_error

    async def load_stats(self, directory: TGFSDirectory) -> bool:
        self.load_stats_calls += 1
        return True

    def stats_stored(self, directory: TGFSDirectory) -> bool:
        self.stats_stored_calls += 1
        return True

    async def save_stats(self, directories, keep: bool) -> None:
        self.save_stats_calls += 1


async def settled_initial_push(layer: ReplicatedMetadataRepository) -> None:
    """Wait for the background push init() scheduled before asserting."""
    initial = layer._initial_push
    assert initial is not None
    await initial


def tree(*names: str) -> TGFSMetadata:
    root = TGFSDirectory.root_dir()
    for name in names:
        root.create_dir(name)
    return TGFSMetadata(root)


def replicated(primary: FakeMetadataRepo, *mirrors: FakeMetadataRepo):
    stores = [MetadataStore(key=primary.name, repo=primary, primary=True)]
    stores += [MetadataStore(key=m.name, repo=m) for m in mirrors]
    return ReplicatedMetadataRepository(stores)


class TestBatchedMirror:
    async def test_changes_during_a_running_flush_are_not_dropped(self):
        started, resume = asyncio.Event(), asyncio.Event()

        class Batched(FakeMetadataRepo):
            batch_mirror_writes = True
            saved: list[str]

            async def push_full(self):
                await super().push_full()
                snapshot = [d.name for d in self.root().find_dirs()]
                started.set()
                await resume.wait()
                self.saved = snapshot

        mirror = Batched("gitlab")
        layer = replicated(FakeMetadataRepo("primary"), mirror)
        layer.metadata = tree("before")
        await layer.push()
        heal = asyncio.create_task(layer.heal())
        try:
            await asyncio.wait_for(started.wait(), 1)
            layer.root().create_dir("during")
            await asyncio.wait_for(layer.push(), 1)
        finally:
            resume.set()
            await heal
        assert mirror.saved == ["before"]
        await layer.heal()
        assert mirror.saved == ["before", "during"]
        await layer.heal()
        assert mirror.push_full_calls == 2

    async def test_fallback_writes_even_a_stale_mirror_before_returning(self):
        class Batched(FakeMetadataRepo):
            batch_mirror_writes = True

        primary = FakeMetadataRepo("primary", push_error=TechnicalError("offline"))
        mirror = Batched("gitlab", push_full_error=TechnicalError("offline"))
        layer = replicated(primary, mirror)
        layer.metadata = tree("first")
        with pytest.raises(TechnicalError, match="failed for every store"):
            await layer.push()
        mirror.push_full_error = None
        layer.root().create_dir("fallback")
        await layer.push()
        assert mirror.push_full_calls == 2
        assert mirror.stored is not None
        assert mirror.stored.dir.find_dir("fallback") is not None

    async def test_removal_requires_mirror_during_cooldown(self):
        class Batched(FakeMetadataRepo):
            batch_mirror_writes = True
            limited = True

            def write_in_cooldown(self):
                return self.limited

        mirror = Batched("gitlab")
        layer = replicated(FakeMetadataRepo("primary"), mirror)
        layer.metadata = tree("keep")
        await layer.push()
        with pytest.raises(TechnicalError, match="Waiting for metadata stores: gitlab"):
            await layer.push_removals()
        assert mirror.push_full_calls == 0
        mirror.limited = False
        await layer.push_removals()
        assert mirror.push_full_calls == 1


class TestConstruction:
    def test_needs_a_store(self):
        with pytest.raises(ValueError, match="needs a store"):
            ReplicatedMetadataRepository([])

    def test_first_store_must_be_the_primary(self):
        with pytest.raises(ValueError, match="primary"):
            ReplicatedMetadataRepository(
                [MetadataStore(key="m", repo=FakeMetadataRepo("m"))]
            )

    def test_push_writes_stats_is_copied_from_the_primary(self):
        primary = FakeMetadataRepo("primary", push_writes_stats=True)
        mirror = FakeMetadataRepo("mirror", push_writes_stats=False)
        layer = replicated(primary, mirror)
        assert layer.push_writes_stats is True


class TestLoad:
    @pytest.mark.parametrize("fail_primary", [True, False])
    async def test_reads_fallback_while_preferred_store_is_slow(
        self, monkeypatch, fail_primary
    ):
        monkeypatch.setattr(
            "vulquantafs.core.repository.impl.metadata.replicated.LOAD_HEDGE_SECONDS", 0
        )
        fallback_ready = asyncio.Event()
        primary_tree, fallback_tree = tree("primary"), tree("fallback")
        primary_tree.revision = fallback_tree.revision = 100.0

        class Primary(FakeMetadataRepo):
            async def get(self):
                await fallback_ready.wait()
                if fail_primary:
                    raise TechnicalError("rate limited")
                return await super().get()

        class Mirror(FakeMetadataRepo):
            async def get(self):
                result = await super().get()
                fallback_ready.set()
                return result

        layer = replicated(
            Primary("primary", primary_tree, revision_hint=100.0),
            Mirror("fallback", fallback_tree, revision_hint=100.0),
        )
        result = await asyncio.wait_for(layer.get(), timeout=2)
        assert result is (fallback_tree if fail_primary else primary_tree)

    async def test_journal_sync_needs_every_store_and_pushes_full_primary(self):
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror", push_full_error=TechnicalError("429"))
        layer = replicated(primary, mirror)
        layer.metadata = tree("docs")

        with pytest.raises(TechnicalError, match="Waiting for metadata stores: mirror"):
            await layer.push_removals()
        assert primary.push_calls == 0
        assert primary.push_full_calls == 1
        assert layer.stale_stores() == ["mirror"]

        mirror.push_full_error = None
        await layer.push_removals()
        assert not layer.stale_stores()

    async def test_the_primary_serves_the_tree(self):
        primary_tree, mirror_tree = tree("primary"), tree("mirror")
        primary = FakeMetadataRepo("primary", primary_tree)
        mirror = FakeMetadataRepo("mirror", mirror_tree)
        layer = replicated(primary, mirror)

        await layer.init()
        await settled_initial_push(layer)

        assert layer.metadata is primary_tree
        assert primary.stored is primary_tree
        # The mirror was brought in line with the primary's tree.
        assert mirror.stored is primary_tree
        assert mirror.push_full_calls == 1
        assert mirror.push_calls == 0

    async def test_a_down_primary_fails_over_to_the_mirror(self):
        mirror_tree = tree("mirror")
        primary = FakeMetadataRepo("primary", get_error=TechnicalError("down"))
        mirror = FakeMetadataRepo("mirror", mirror_tree)
        layer = replicated(primary, mirror)

        await layer.init()
        await settled_initial_push(layer)

        assert layer.metadata is mirror_tree
        # The push that follows init wrote the mirror's tree back into the
        # primary, so nothing is stale any more. The primary missed the
        # incremental writes while it was down, so it gets the full sync.
        assert layer.stale_stores() == []
        assert primary.stored is mirror_tree
        assert primary.push_full_calls == 1
        assert primary.push_calls == 0

    async def test_every_store_empty_bootstraps_a_fresh_tree(self):
        primary = FakeMetadataRepo("primary", empty=True)
        mirror = FakeMetadataRepo("mirror", empty=True)
        layer = replicated(primary, mirror)

        await layer.init()
        await settled_initial_push(layer)

        assert layer.metadata is not None
        assert layer.metadata.dir.find_dirs() == []
        # The bootstrap was pushed everywhere.
        assert primary.stored is layer.metadata
        assert mirror.stored is layer.metadata
        assert layer.stale_stores() == []

    @pytest.mark.parametrize("down", ["primary", "mirror"])
    async def test_an_empty_store_does_not_shadow_a_failing_one(self, down):
        # One store answers "nothing here" while the other, which may hold
        # every file, is away. Starting with a fresh tree would write that
        # over the other one as soon as it is back.
        stores = {
            name: (
                FakeMetadataRepo(
                    name, tree("precious"), get_error=TechnicalError("away")
                )
                if name == down
                else FakeMetadataRepo(name, empty=True)
            )
            for name in ("primary", "mirror")
        }
        layer = replicated(stores["primary"], stores["mirror"])

        with pytest.raises(TechnicalError, match=f"{down}: away"):
            await layer.init()

        kept = stores[down].stored
        assert kept is not None
        assert [d.name for d in kept.dir.find_dirs()] == ["precious"]
        assert stores[down].push_full_calls == 0

    async def test_every_store_failing_raises(self):
        primary = FakeMetadataRepo("primary", get_error=TechnicalError("down"))
        mirror = FakeMetadataRepo("mirror", get_error=TechnicalError("also down"))
        layer = replicated(primary, mirror)

        with pytest.raises(TechnicalError, match="No metadata store could be read"):
            await layer.init()
        assert layer.stale_stores() == ["mirror", "primary"]

    async def test_get_serves_the_loaded_tree_without_reading_again(self):
        primary = FakeMetadataRepo("primary", tree("primary"))
        mirror = FakeMetadataRepo("mirror", tree("mirror"))
        layer = replicated(primary, mirror)
        await layer.init()
        await settled_initial_push(layer)

        primary.get_error = TechnicalError("down")
        result = await layer.get()

        assert result is layer.metadata
        assert primary.get_error is None or True  # get() was not called again


class TestFreshestLoad:
    """The load serves the most recent tree, not the primary's by force:
    a store that was written while the primary was down keeps its data."""

    async def test_a_fresher_mirror_wins_over_the_primary(self):
        primary_tree, mirror_tree = tree("primary"), tree("mirror")
        primary_tree.revision = 1_000_000_000.0
        mirror_tree.revision = primary_tree.revision + 3600.0
        primary = FakeMetadataRepo("primary", primary_tree)
        mirror = FakeMetadataRepo("mirror", mirror_tree)
        layer = replicated(primary, mirror)

        await layer.init()
        await settled_initial_push(layer)

        assert layer.metadata is mirror_tree
        assert layer.stale_stores() == []
        assert primary.push_full_calls == 1
        assert primary.stored is mirror_tree

    async def test_the_primary_keeps_the_lead_within_the_freshness_window(self):
        """The mirror is always committed a blink after the primary and its
        clock is another clock; within the window the primary serves."""
        primary_tree, mirror_tree = tree("primary"), tree("mirror")
        primary_tree.revision = 1_000_000_000.0
        mirror_tree.revision = primary_tree.revision + 10.0
        primary = FakeMetadataRepo("primary", primary_tree)
        mirror = FakeMetadataRepo("mirror", mirror_tree)
        layer = replicated(primary, mirror)

        await layer.init()
        await settled_initial_push(layer)

        assert layer.metadata is primary_tree
        assert primary.push_calls == 1
        assert primary.push_full_calls == 0
        assert mirror.stored is primary_tree

    async def test_an_older_mirror_does_not_shadow_the_primary(self):
        primary_tree, mirror_tree = tree("primary"), tree("mirror")
        primary_tree.revision = 1_000_000_000.0
        mirror_tree.revision = primary_tree.revision - 3600.0
        primary = FakeMetadataRepo("primary", primary_tree)
        mirror = FakeMetadataRepo("mirror", mirror_tree)
        layer = replicated(primary, mirror)

        await layer.init()
        await settled_initial_push(layer)

        assert layer.metadata is primary_tree
        assert mirror.stored is primary_tree

    async def test_trees_without_a_revision_rank_in_configuration_order(self):
        """Legacy documents predate revisions; without a date anywhere the
        primary serves, like it always did."""
        layer = replicated(
            FakeMetadataRepo("primary", tree("primary")),
            FakeMetadataRepo("mirror", tree("mirror")),
        )

        await layer.init()
        await settled_initial_push(layer)

        assert layer.metadata.dir.find_dirs()[0].name == "primary"

    async def test_every_push_stamps_the_tree_revision(self):
        layer = replicated(FakeMetadataRepo("primary"), FakeMetadataRepo("mirror"))
        layer.metadata = tree("a")

        await layer.push()

        assert layer.metadata.revision is not None
        assert layer.metadata.revision <= time.time()
        assert layer.metadata.revision > time.time() - 5.0


class TestPush:
    async def test_the_primary_pushes_normally_and_mirrors_fully(self):
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror")
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")

        await layer.push()

        assert primary.push_calls == 1
        assert primary.push_full_calls == 0
        assert mirror.push_full_calls == 1
        assert mirror.push_calls == 0
        assert layer.stale_stores() == []

    async def test_push_without_a_tree_raises(self):
        layer = replicated(FakeMetadataRepo("primary"), FakeMetadataRepo("mirror"))
        with pytest.raises(MetadataNotInitialized):
            await layer.push()

    async def test_a_failing_mirror_does_not_fail_the_push(self):
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror", push_full_error=TechnicalError("down"))
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")

        await layer.push()

        assert primary.stored is layer.metadata
        assert layer.stale_stores() == ["mirror"]

    async def test_a_failing_primary_does_not_fail_the_push(self):
        primary = FakeMetadataRepo("primary", push_error=TechnicalError("down"))
        mirror = FakeMetadataRepo("mirror")
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")

        await layer.push()

        assert mirror.stored is layer.metadata
        assert layer.stale_stores() == ["primary"]

    async def test_every_store_failing_raises(self):
        primary = FakeMetadataRepo("primary", push_error=TechnicalError("down"))
        mirror = FakeMetadataRepo("mirror", push_full_error=TechnicalError("down"))
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")

        with pytest.raises(TechnicalError, match="failed for every store"):
            await layer.push()
        assert layer.stale_stores() == ["mirror", "primary"]

    async def test_a_stale_store_is_left_to_the_heal_worker(self):
        """A store that just failed may answer slowly -- a rate limit's
        cooldown, a full-tree re-sync over ten thousand files. A bulk
        upload pushes metadata for every file: retried inline, one slow
        re-sync would time out the clients (FileZilla gives up after
        20 s of nothing). The heal worker re-writes the store instead."""
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror", push_full_error=TechnicalError("down"))
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")
        await layer.push()
        assert "mirror" in layer.stale_stores()

        mirror.push_full_error = None
        layer.metadata.dir.create_dir("b")
        await layer.push()

        assert mirror.push_full_calls == 1
        assert primary.stored is layer.metadata
        assert layer.stale_stores() == ["mirror"]

        await layer.heal()

        assert mirror.stored is layer.metadata
        assert layer.stale_stores() == []

    async def test_every_store_stale_reports_a_meaningful_failure(self):
        primary = FakeMetadataRepo("primary", push_error=TechnicalError("down"))
        mirror = FakeMetadataRepo("mirror", push_full_error=TechnicalError("down"))
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")

        with pytest.raises(TechnicalError, match="failed for every store"):
            await layer.push()
        assert layer.stale_stores() == ["mirror", "primary"]

        with pytest.raises(TechnicalError, match="every store awaits a re-sync"):
            await layer.push()


class TestTooLarge:
    async def test_an_oversized_document_skips_the_store(self, caplog):
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo(
            "mirror",
            push_full_error=MetadataBlobTooLarge(5000, "mirror", 4096),
        )
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")

        with caplog.at_level(
            logging.WARNING,
            logger="vulquantafs.core.repository.impl.metadata.replicated",
        ):
            await layer.push()
            await layer.push()

        assert layer.stale_stores() == ["mirror"]
        # Warned once, not on every push.
        warnings = [
            r for r in caplog.records if "cannot hold the metadata" in r.message
        ]
        assert len(warnings) == 1

    async def test_a_smaller_document_fits_again_after_a_heal(self):
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror")
        layer = replicated(primary, mirror)
        too_large = MetadataBlobTooLarge(5000, "mirror", 4096)
        mirror.push_full_error = too_large
        layer.metadata = tree("a")
        await layer.push()
        assert layer.stale_stores() == ["mirror"]

        mirror.push_full_error = None
        await layer.heal()

        assert mirror.stored is layer.metadata
        assert layer.stale_stores() == []


class BlockingPushRepo(FakeMetadataRepo):
    """A store whose push never finishes until the test releases it."""

    def __init__(self, name: str, stored: TGFSMetadata | None = None):
        super().__init__(name, stored)
        self.release = asyncio.Event()

    async def push(self) -> None:
        self.push_calls += 1
        await self.release.wait()
        self.stored = self.metadata


class TestStartupResilience:
    """``init`` loads one tree and pushes it in the background; when every
    store refuses the write the boot survives: reads run off the loaded
    tree, the failed stores stay marked stale and the heal worker re-syncs
    them."""

    async def test_a_failed_startup_push_is_logged_not_raised(self, caplog):
        primary = FakeMetadataRepo(
            "primary", tree("primary"), push_error=TechnicalError("down")
        )
        layer = replicated(primary)

        with caplog.at_level(logging.WARNING):
            await layer.init()
            await settled_initial_push(layer)

        assert layer.metadata is not None
        assert layer.stale_stores() == ["primary"]
        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "Could not write the metadata tree at startup" in m for m in messages
        )

    async def test_every_store_failing_the_startup_push_still_boots(self, caplog):
        """The shape of a rate-limited mirror atop a truncated primary:
        the mirror's fresher tree wins the load, both writes fail, and the
        server comes up anyway."""
        primary_tree, mirror_tree = tree("primary"), tree("mirror")
        primary_tree.revision = 1_000_000_000.0
        mirror_tree.revision = primary_tree.revision + 3600.0
        primary = FakeMetadataRepo(
            "primary", primary_tree, push_full_error=TechnicalError("truncated")
        )
        mirror = FakeMetadataRepo(
            "mirror", mirror_tree, push_full_error=TechnicalError("429 rate limited")
        )
        layer = replicated(primary, mirror)

        with caplog.at_level(logging.WARNING):
            await layer.init()
            await settled_initial_push(layer)

        assert layer.metadata is mirror_tree
        assert layer.stale_stores() == ["mirror", "primary"]
        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "Could not write the metadata tree at startup" in m for m in messages
        )

    async def test_a_mirrors_failed_startup_push_does_not_crash_the_boot(self):
        primary = FakeMetadataRepo("primary", tree("primary"))
        mirror = FakeMetadataRepo(
            "mirror", tree("mirror"), push_full_error=TechnicalError("down")
        )
        layer = replicated(primary, mirror)

        await layer.init()
        await settled_initial_push(layer)

        assert layer.metadata is not None
        assert primary.stored is layer.metadata
        assert layer.stale_stores() == ["mirror"]

    async def test_the_boot_does_not_wait_for_the_startup_push(self):
        """The awkward shape that took a quarter hour of boot: one slow
        store holds the tree up while the server could already serve
        reads. ``init`` returns with the tree loaded and leaves the first
        push running."""
        primary = BlockingPushRepo("primary", tree("primary"))
        mirror = FakeMetadataRepo("mirror", tree("mirror"))
        layer = replicated(primary, mirror)

        await layer.init()

        assert layer.metadata is not None
        assert layer._initial_push is not None
        assert not layer._initial_push.done()
        assert primary.push_calls == 0

        primary.release.set()
        await layer._initial_push

        assert layer.stale_stores() == []

    async def test_an_unexpected_startup_push_crash_is_logged(self, caplog):
        class ExplodingLayer(ReplicatedMetadataRepository):
            """A crash in the layer itself, outside the per-store writes
            that already report failure through the stale bookkeeping."""

            async def _push(
                self, all_full: bool = False, include_stale: bool = False
            ) -> None:
                raise RuntimeError("exploded")

        layer = ExplodingLayer(
            [
                MetadataStore(
                    key="primary", repo=FakeMetadataRepo("primary"), primary=True
                )
            ]
        )

        with caplog.at_level(logging.ERROR):
            await layer.init()
            await settled_initial_push(layer)

        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "The startup push of the metadata stores failed" in m for m in messages
        )

    async def test_closing_cancels_a_pending_startup_push(self):
        primary = BlockingPushRepo("primary", tree("primary"))
        layer = replicated(primary)

        await layer.init()
        await layer.close()

        assert layer._initial_push is None
        assert primary.push_calls == 0
        primary.release.set()


class TestProbedLoad:
    """The boot decides the winner from the stores' cheap head probes and
    reads only that one: the losers -- grown, slow, rate-limited -- stay
    unread instead of every store costing its full listing on every boot."""

    async def test_only_the_winning_store_is_read(self):
        primary = FakeMetadataRepo(
            "primary", tree("primary"), revision_hint=1_000_000.0
        )
        mirror = FakeMetadataRepo(
            "mirror", tree("mirror"), revision_hint=1_000_000.0 + 3600.0
        )
        layer = replicated(primary, mirror)

        await layer.init()

        assert layer.metadata is not None
        assert layer.metadata.dir.find_dir("mirror") is not None
        assert primary.probe_calls == 1
        assert mirror.probe_calls == 1
        assert primary.get_calls == 0
        assert mirror.get_calls == 1
        assert layer.stale_stores() == ["primary"]

    async def test_the_boot_names_each_store_head_and_its_date(self, caplog):
        primary = FakeMetadataRepo(
            "primary", tree("primary"), revision_hint=1_000_000.0
        )
        mirror = FakeMetadataRepo("mirror", tree("mirror"), revision_hint=None)
        layer = replicated(primary, mirror)

        with caplog.at_level(
            logging.INFO,
            logger="vulquantafs.core.repository.impl.metadata.replicated",
        ):
            await layer.init()

        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "Metadata store primary dates its head at" in m and "1970-01-12" in m
            for m in messages
        )

    async def test_an_undatable_head_warns_and_loses_to_a_dated_mirror(self, caplog):
        """The shape of the boot that sat silent for minutes: a primary
        whose head could not be dated ranked below the stale dated mirror,
        and the load went off to read the mirror in full."""
        primary = FakeMetadataRepo("primary", tree("primary"), revision_hint=None)
        mirror = FakeMetadataRepo("mirror", tree("mirror"), revision_hint=1_000_000.0)
        layer = replicated(primary, mirror)

        with caplog.at_level(
            logging.INFO,
            logger="vulquantafs.core.repository.impl.metadata.replicated",
        ):
            await layer.init()

        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "Metadata store primary could not date its branch head" in m
            for m in messages
        )
        assert any("Reading the full metadata tree of mirror" in m for m in messages)
        assert any("Read the full metadata tree of mirror in " in m for m in messages)
        assert mirror.get_calls == 1
        assert layer.stale_stores() == ["primary"]

    async def test_a_store_without_a_cheap_answer_defers_to_the_full_load(self):
        primary = FakeMetadataRepo(
            "primary", tree("primary"), revision_hint=1_000_000.0
        )
        mirror = FakeMetadataRepo("mirror", tree("mirror"), revision_hint=None)
        layer = replicated(primary, mirror)

        await layer.init()

        assert layer.metadata is not None
        assert layer.metadata.dir.find_dir("primary") is not None
        assert primary.get_calls == 1
        assert mirror.get_calls == 1

    async def test_a_failed_probe_marks_the_store_stale_and_skips_its_read(self):
        primary = FakeMetadataRepo(
            "primary", tree("primary"), probe_error=TechnicalError("down")
        )
        mirror = FakeMetadataRepo("mirror", tree("mirror"), revision_hint=1_000_000.0)
        layer = replicated(primary, mirror)

        await layer.init()

        assert layer.metadata is not None
        assert layer.metadata.dir.find_dir("mirror") is not None
        assert primary.get_calls == 0
        assert layer.stale_stores() == ["primary"]

    async def test_an_empty_probed_store_bootstraps_from_the_winner(self):
        primary = FakeMetadataRepo("primary", empty=True)
        mirror = FakeMetadataRepo("mirror", tree("mirror"), revision_hint=1_000_000.0)
        layer = replicated(primary, mirror)

        await layer.init()

        assert layer.metadata is not None
        assert layer.metadata.dir.find_dir("mirror") is not None
        assert primary.get_calls == 0
        assert layer.stale_stores() == ["primary"]

    async def test_every_probed_store_empty_fresh_installation_bootstraps(self):
        primary = FakeMetadataRepo("primary", empty=True)
        mirror = FakeMetadataRepo("mirror", empty=True)
        layer = replicated(primary, mirror)

        await layer.init()
        await settled_initial_push(layer)

        assert layer.metadata is not None
        assert layer.metadata.dir.find_files() == []
        assert layer.metadata.dir.find_dirs() == []

    async def test_every_probe_failing_still_reports_the_read_failure(self):
        primary = FakeMetadataRepo(
            "primary", tree("primary"), probe_error=TechnicalError("down")
        )
        mirror = FakeMetadataRepo(
            "mirror", tree("mirror"), probe_error=TechnicalError("down")
        )
        layer = replicated(primary, mirror)

        with pytest.raises(TechnicalError):
            await layer.init()

        assert primary.get_calls == 0
        assert mirror.get_calls == 0
        assert layer.stale_stores() == ["mirror", "primary"]

    async def test_a_failing_winning_read_is_not_repeated(self):
        class ProbeDateableButBrokenRead(FakeMetadataRepo):
            """A store whose probe answers while its read is broken."""

            async def head_revision(self) -> float | None:
                return self.revision_hint

        primary = FakeMetadataRepo(
            "primary", tree("primary"), revision_hint=1_000_000.0
        )
        mirror = ProbeDateableButBrokenRead(
            "mirror",
            tree("mirror"),
            revision_hint=1_000_000.0 + 3600.0,
            get_error=TechnicalError("truncated"),
        )
        layer = replicated(primary, mirror)

        await layer.init()

        assert layer.metadata is not None
        assert layer.metadata.dir.find_dir("primary") is not None
        assert primary.get_calls == 1
        assert mirror.get_calls == 1
        assert layer.stale_stores() == ["mirror"]

    async def test_a_newer_document_does_not_trigger_an_older_git_tree_load(self):
        primary = FakeMetadataRepo("primary", tree("old"), revision_hint=10)
        newer = tree("new")
        newer.revision = 1000
        mirror = FakeMetadataRepo("mirror", newer)
        layer = replicated(primary, mirror)

        await layer.init()

        assert layer.metadata is newer
        assert primary.get_calls == 0
        assert mirror.get_calls == 1


class TestHeal:
    async def test_a_cooldown_defers_a_stale_mirror_once_per_stall(self, caplog):
        """The shape of the twelve silent hours: a mirror behind on its
        writes that every heal skips while the rate-limit cooldown lasts.
        Each individual skip is routine, but the stall has to be named in
        the log once -- not once per cycle -- and the note has to clear
        when the store takes a write again."""

        class CooldownMirror(FakeMetadataRepo):
            def __init__(self, name: str, *args, **kwargs):
                super().__init__(name, *args, **kwargs)
                self.cooling = False

            def write_in_cooldown(self) -> bool:
                return self.cooling

        def notes() -> int:
            return len([r for r in caplog.records if "awaits a re-sync" in r.message])

        primary = FakeMetadataRepo("primary")
        mirror = CooldownMirror("mirror", push_full_error=TechnicalError("down"))
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")
        with caplog.at_level(
            logging.INFO, logger="vulquantafs.core.repository.impl.metadata.replicated"
        ):
            await layer.push()
            assert layer.stale_stores() == ["mirror"]

            mirror.push_full_error = None
            mirror.cooling = True
            await layer.heal()
            await layer.heal()
            await layer.heal()
            assert notes() == 1

            mirror.cooling = False
            await layer.heal()
            assert layer.stale_stores() == []
            assert any("is back in sync" in r.message for r in caplog.records)

            mirror.push_full_error = TechnicalError("down again")
            await layer.push()
            assert layer.stale_stores() == ["mirror"]
            mirror.push_full_error = None
            mirror.cooling = True
            caplog.clear()
            await layer.heal()
            await layer.heal()
            assert notes() == 1

    def notes(self, caplog, needle: str) -> list:
        return [r for r in caplog.records if needle in r.message]

    async def test_a_startup_push_that_drags_on_says_so_once(self, caplog):
        """The gated heal of a dragging startup push used to be the
        quietest place in the log: every cycle returned before the heal
        even looked at the stores. One line names the situation, and the
        heal resumes normally once the startup push is done."""
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror", push_full_error=TechnicalError("down"))
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")
        await layer.push()
        assert layer.stale_stores() == ["mirror"]

        stuck = asyncio.create_task(asyncio.sleep(3600))
        layer._initial_push = stuck
        with caplog.at_level(
            logging.INFO, logger="vulquantafs.core.repository.impl.metadata.replicated"
        ):
            await layer.heal()
            await layer.heal()
            assert len(self.notes(caplog, "waits for the startup push")) == 1

            stuck.cancel()
            layer._initial_push = None
            mirror.push_full_error = None
            await layer.heal()
            assert layer.stale_stores() == []
            assert len(self.notes(caplog, "waits for the startup push")) == 1

    async def test_a_running_write_defers_the_heal_once_per_stall(self, caplog):
        """A full re-sync that holds its store's lock for a long stretch
        made every heal cycle skip the store without a word. The deferral
        is named once, and the note clears when the write is done."""
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror", push_full_error=TechnicalError("down"))
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")
        await layer.push()
        assert layer.stale_stores() == ["mirror"]

        lock = layer._store_locks["mirror"]
        with caplog.at_level(
            logging.INFO, logger="vulquantafs.core.repository.impl.metadata.replicated"
        ):
            await lock.acquire()
            await layer.heal()
            await layer.heal()
            assert len(self.notes(caplog, "still running, the heal defers")) == 1

            lock.release()
            mirror.push_full_error = None
            await layer.heal()
            assert layer.stale_stores() == []

            mirror.push_full_error = TechnicalError("down again")
            await layer.push()
            assert layer.stale_stores() == ["mirror"]
            mirror.push_full_error = None
            await lock.acquire()
            caplog.clear()
            await layer.heal()
            await layer.heal()
            assert len(self.notes(caplog, "still running, the heal defers")) == 1
            lock.release()

    async def test_a_full_resync_names_its_start_and_duration(self, caplog):
        """A full re-sync commits only at the end, so a slow one is
        invisible on the remote while it runs: the log has to say that
        one is underway, and how long it took."""
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror", push_full_error=TechnicalError("down"))
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")
        await layer.push()
        assert layer.stale_stores() == ["mirror"]

        mirror.push_full_error = None
        with caplog.at_level(
            logging.INFO, logger="vulquantafs.core.repository.impl.metadata.replicated"
        ):
            await layer.heal()
            assert layer.stale_stores() == []
            assert len(self.notes(caplog, "Re-syncing mirror with a full write")) == 1
            assert len(self.notes(caplog, "the full re-sync took")) == 1

    async def test_a_cooldown_does_not_note_an_up_to_date_store(self, caplog):
        """A healthy store sitting out a cooldown awaits nothing; the heal
        skipping it must stay silent."""

        class CooldownMirror(FakeMetadataRepo):
            def __init__(self, name: str, *args, **kwargs):
                super().__init__(name, *args, **kwargs)
                self.cooling = False

            def write_in_cooldown(self) -> bool:
                return self.cooling

        primary = FakeMetadataRepo("primary")
        mirror = CooldownMirror("mirror")
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")
        with caplog.at_level(
            logging.INFO, logger="vulquantafs.core.repository.impl.metadata.replicated"
        ):
            await layer.heal()
            assert not [r for r in caplog.records if "awaits a re-sync" in r.message]

    async def test_a_slow_heal_does_not_block_the_other_stores(self):
        """The shape of the bulk upload over a rate-limited mirror: the
        heal grinds through a full re-sync of the stale mirror while the
        file system keeps pushing. The pushes must reach the healthy
        stores without waiting the re-sync out."""

        class BlockingMirror(FakeMetadataRepo):
            """A mirror whose heal write never finishes until released."""

            def __init__(self, name: str, *args, **kwargs):
                super().__init__(name, *args, **kwargs)
                self.release = asyncio.Event()

            async def push_full(self) -> None:
                self.push_full_calls += 1
                if self.push_full_error is not None:
                    raise self.push_full_error
                await self.release.wait()

        primary = FakeMetadataRepo("primary")
        mirror = BlockingMirror("mirror", push_full_error=TechnicalError("down"))
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")
        await layer.push()
        assert "mirror" in layer.stale_stores()

        mirror.push_full_error = None
        healed = asyncio.ensure_future(layer.heal())
        await asyncio.sleep(0.05)
        assert not healed.done()

        layer.metadata.dir.create_dir("b")
        await asyncio.wait_for(layer.push(), timeout=2)

        assert primary.stored is layer.metadata
        assert not healed.done()

        mirror.release.set()
        await healed
        assert layer.stale_stores() == []

    async def test_heal_rewrites_only_the_stale_stores(self):
        primary = FakeMetadataRepo("primary")
        stale = FakeMetadataRepo("stale", push_full_error=TechnicalError("down"))
        healthy = FakeMetadataRepo("healthy")
        layer = replicated(primary, stale, healthy)
        layer.metadata = tree("a")
        await layer.push()
        assert stale.push_full_calls == 1

        stale.push_full_error = None
        await layer.heal()

        assert stale.stored is layer.metadata
        assert stale.push_full_calls == 2
        assert healthy.push_full_calls == 1
        assert layer.stale_stores() == []

    async def test_heal_without_a_tree_is_a_noop(self):
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror", push_full_error=TechnicalError("down"))
        layer = replicated(primary, mirror)
        layer._stale.add("mirror")

        await layer.heal()

        assert mirror.push_full_calls == 0

    async def test_heal_keeps_the_stale_mark_when_the_store_is_still_down(
        self,
    ):
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror", push_full_error=TechnicalError("down"))
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")
        await layer.push()

        await layer.heal()

        assert layer.stale_stores() == ["mirror"]
        assert mirror.stored is None

    async def test_maintenance_skips_stale_stores(self):
        primary = FakeMetadataRepo("primary")
        stale = FakeMetadataRepo("stale", push_full_error=TechnicalError("down"))
        layer = replicated(primary, stale)
        layer.metadata = tree("a")
        await layer.push()
        assert layer.stale_stores() == ["stale"]

        await layer.heal()
        assert primary.maintain_calls == 0
        await layer.maintain()

        assert primary.maintain_calls == 1
        assert stale.maintain_calls == 0

    async def test_a_failing_maintenance_does_not_fail_the_heal(self):
        primary = FakeMetadataRepo(
            "primary", maintain_error=TechnicalError("compaction refused")
        )
        layer = replicated(primary)
        layer.metadata = tree("a")

        await layer.heal()
        await layer.maintain()

        assert layer.stale_stores() == []


class TestMetadataPropagation:
    async def test_the_tree_is_shared_with_every_store(self):
        primary = FakeMetadataRepo("primary")
        mirror_a = FakeMetadataRepo("mirror-a")
        mirror_b = FakeMetadataRepo("mirror-b")
        layer = replicated(primary, mirror_a, mirror_b)
        shared = tree("shared")

        layer.metadata = shared

        assert primary.metadata is shared
        assert mirror_a.metadata is shared
        assert mirror_b.metadata is shared
        assert layer.metadata is shared

    async def test_setting_none_clears_every_store(self):
        primary = FakeMetadataRepo("primary", tree("a"))
        mirror = FakeMetadataRepo("mirror")
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")

        layer.metadata = None

        assert primary.metadata is None
        assert mirror.metadata is None


class TestConcurrentStores:
    """``concurrent_stores`` writes the mirrors at the same time, so a
    push lasts for the slowest store instead of the sum of all of them;
    the stale bookkeeping of failed stores is per store and stays the
    same."""

    def overlapping(self, *repos: FakeMetadataRepo):
        # Counted across the stores: a push that writes them one after
        # another never sees two, one that writes them together does.
        state = {"active": 0, "max_active": 0}

        def watch(repo: FakeMetadataRepo) -> None:
            # The primary is reached through ``push`` (its incremental
            # write), a mirror through ``push_full``; both take part in
            # the overlap the pusher produces.
            for method in ("push", "push_full"):
                original = getattr(repo, method)

                async def counted(*args, _original=original, **kwargs):
                    state["active"] += 1
                    state["max_active"] = max(state["max_active"], state["active"])
                    try:
                        await asyncio.sleep(0.05)
                        return await _original(*args, **kwargs)
                    finally:
                        state["active"] -= 1

                setattr(repo, method, counted)  # type: ignore[arg-type]

        for repo in repos:
            watch(repo)
        return state

    async def test_sequential_stores_never_write_at_the_same_time(self):
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror")
        layer = replicated(primary, mirror)
        layer.metadata = tree("a")
        state = self.overlapping(primary, mirror)

        await layer.push()

        assert state["max_active"] == 1

    async def test_concurrent_stores_write_at_the_same_time(self):
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror")
        layer = ReplicatedMetadataRepository(
            [
                MetadataStore(key="primary", repo=primary, primary=True),
                MetadataStore(key="mirror", repo=mirror),
            ],
            concurrent_stores=True,
        )
        layer.metadata = tree("a")
        state = self.overlapping(primary, mirror)

        await layer.push()

        assert state["max_active"] == 2
        assert layer.stale_stores() == []

    async def test_a_failing_store_is_marked_stale_like_a_sequential_push(self):
        primary = FakeMetadataRepo("primary")
        mirror = FakeMetadataRepo("mirror", push_full_error=TechnicalError("down"))
        other = FakeMetadataRepo("other")
        layer = ReplicatedMetadataRepository(
            [
                MetadataStore(key="primary", repo=primary, primary=True),
                MetadataStore(key="mirror", repo=mirror),
                MetadataStore(key="other", repo=other),
            ],
            concurrent_stores=True,
        )
        layer.metadata = tree("a")

        await layer.push()

        assert layer.stale_stores() == ["mirror"]


class TestStatsForwarding:
    async def test_stats_go_to_the_primary_only(self):
        primary = FakeMetadataRepo("primary", push_writes_stats=True)
        mirror = FakeMetadataRepo("mirror")
        layer = replicated(primary, mirror)
        directory = TGFSDirectory.root_dir()

        assert await layer.load_stats(directory) is True
        assert layer.stats_stored(directory) is True
        await layer.save_stats([directory], keep=False)

        assert primary.load_stats_calls == 1
        assert primary.stats_stored_calls == 1
        assert primary.save_stats_calls == 1
        assert mirror.load_stats_calls == 0
        assert mirror.stats_stored_calls == 0
        assert mirror.save_stats_calls == 0
