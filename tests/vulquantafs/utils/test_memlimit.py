"""Soft memory budget behaviour (issue #30, section 3)."""

from vulquantafs.memlimit import MemoryBudget

MiB = 1024 * 1024


def _budget(max_mb, used_mb):
    return MemoryBudget(max_mb, _rss_bytes_fn=lambda: int(used_mb * MiB))


class TestMemoryBudget:
    def test_no_limit_always_allows(self):
        budget = _budget(None, 999_999)
        assert budget.over_limit() is False
        assert budget.allow_new_heavy_operation() is True
        assert budget.max_bytes is None

    def test_under_limit_allows(self):
        budget = _budget(512, 256)
        assert budget.over_limit() is False
        assert budget.allow_new_heavy_operation() is True

    def test_over_limit_defers_new_work_without_raising(self):
        budget = _budget(512, 1024)
        assert budget.over_limit() is True
        # Deferral is the caller's signal; the budget itself never kills
        # or raises -- reaching it must not terminate the process.
        assert budget.allow_new_heavy_operation() is False

    def test_status_dict_shape(self):
        budget = _budget(512, 256)
        assert budget.status_dict() == {
            "current_mb": 256.0,
            "max_mb": 512,
            "over_limit": False,
            "allow_new_heavy_operation": True,
        }

    def test_describe_mentions_budget(self):
        assert "512 MiB" in _budget(512, 256).describe()
        assert "no explicit budget" in _budget(None, 256).describe()
