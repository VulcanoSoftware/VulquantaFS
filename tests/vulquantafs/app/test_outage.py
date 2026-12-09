"""Simulated outage store: independence, persistence, history (issue #30)."""

import pytest
from vulquantafs.outage import OutageStore


class TestOutageStore:
    def test_defaults_are_operational_and_marked_simulated(self):
        store = OutageStore()
        public = store.get_public()
        assert public["simulated"] is True
        assert set(public["services"]) == {"telegram", "discord", "github", "gitlab"}
        assert all(
            entry["status"] == "operational" for entry in public["services"].values()
        )

    def test_services_are_independent(self):
        store = OutageStore()
        store.set_status("telegram", "major_outage", "alice")
        public = store.get_public()["services"]
        assert public["telegram"]["status"] == "major_outage"
        assert public["discord"]["status"] == "operational"
        assert public["github"]["status"] == "operational"
        assert public["gitlab"]["status"] == "operational"

    def test_all_documented_statuses_are_accepted(self):
        store = OutageStore()
        for status in (
            "operational",
            "degraded",
            "partial_outage",
            "major_outage",
            "maintenance",
        ):
            updated = store.set_status("discord", status, "alice")
            assert updated.status == status

    def test_unknown_service_and_status_raise(self):
        store = OutageStore()
        with pytest.raises(ValueError, match="unknown service"):
            store.set_status("slack", "operational", "alice")
        with pytest.raises(ValueError, match="unknown status"):
            store.set_status("telegram", "bogus", "alice")

    def test_no_change_records_no_incident(self):
        store = OutageStore()
        store.set_status("github", "degraded", "alice", message="slow")
        store.set_status("github", "degraded", "bob", message="slow")
        [entry] = store.history()
        assert entry["admin"] == "alice"
        # ...but the latest actor is still recorded on the status itself.
        assert store.get_public()["services"]["github"]["updated_by"] == "bob"

    def test_history_is_newest_first_and_limited(self):
        store = OutageStore()
        store.set_status("telegram", "degraded", "alice")
        store.set_status("discord", "maintenance", "alice")
        store.set_status("telegram", "operational", "bob")
        history = store.history()
        assert [e["service"] for e in history] == ["telegram", "discord", "telegram"]
        assert history[0]["admin"] == "bob"
        assert len(store.history(limit=2)) == 2

    def test_persists_across_restarts(self, tmp_path):
        path = str(tmp_path / "outage_state.json")
        store = OutageStore(path)
        store.set_status(
            "gitlab", "partial_outage", "alice", message="deploy", eta="2026-12-09T12:00:00Z"
        )
        reopened = OutageStore(path)
        entry = reopened.get_public()["services"]["gitlab"]
        assert entry["status"] == "partial_outage"
        assert entry["message"] == "deploy"
        assert entry["eta"] == "2026-12-09T12:00:00Z"
        assert len(reopened.history()) == 1

    def test_corrupt_state_file_starts_fresh(self, tmp_path):
        path = tmp_path / "outage_state.json"
        path.write_text("{not json", encoding="utf-8")
        store = OutageStore(str(path))
        assert store.get_public()["services"]["telegram"]["status"] == "operational"

    def test_reset_restores_operational_and_clears_fields(self):
        store = OutageStore()
        store.set_status("discord", "major_outage", "alice", message="x", eta="soon")
        reset = store.reset("discord", "bob")
        assert reset.status == "operational"
        assert reset.message == ""
        assert reset.eta is None
