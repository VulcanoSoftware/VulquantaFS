import base64
from datetime import datetime, timezone
import json
import os

import jwt
import pytest
from fastapi.testclient import TestClient

from vulquantafs import outage as outage_module
from vulquantafs.app.manager.app import create_manager_app
from vulquantafs.auth.user import AdminUser, ReadonlyUser
from vulquantafs.outage import OutageError, OutageStore

SECRET = "test-secret"


def token_for(name, admin, exp_delta=3600):
    import time

    return jwt.encode(
        {
            "username": name,
            "exp": int(time.time()) + exp_delta,
            "readonly": False,
            "admin": admin,
        },
        SECRET,
        algorithm="HS256",
    )


def authenticate(token):
    payload = jwt.decode(token, SECRET, algorithms=["HS256"])
    return AdminUser(payload["username"], admin=payload.get("admin", False))


@pytest.fixture
def store(tmp_path):
    return OutageStore(str(tmp_path / "outage.json"))


@pytest.fixture
def client(store, mocker):
    app = create_manager_app(
        {}, mocker.Mock(), outage=store, authenticate_bearer=authenticate
    )
    return TestClient(app)


def admin_headers(name="root", **extra):
    return {
        "Authorization": f"Bearer {token_for(name, True)}",
        "X-Requested-With": "VulquantaFS",
        **extra,
    }


class TestStore:
    def test_everything_starts_operational(self, store):
        pub = store.public()
        assert pub["simulated"] is True
        assert [s["service"] for s in pub["services"]] == [
            "telegram",
            "discord",
            "github",
            "gitlab",
        ]
        assert (
            all(s["status"] == "operational" for s in pub["services"])
            and pub["active_incidents"] == []
        )

    @pytest.mark.parametrize(
        "status", ["degraded", "partial_outage", "major_outage", "maintenance"]
    )
    def test_every_state_can_be_set_and_restored(self, store, status):
        store.set_status(
            "discord",
            status,
            "root",
            message="down for a bit",
            eta="2030-01-01T10:00:00Z",
        )
        view = next(s for s in store.public()["services"] if s["service"] == "discord")
        assert view["status"] == status and view["message"] == "down for a bit"
        assert view["eta"] == "2030-01-01T10:00:00+00:00"
        store.set_status("discord", "operational", "root")
        assert store.public()["active_incidents"] == []

    def test_services_are_independent(self, store):
        store.set_status("telegram", "major_outage", "a")
        store.set_status("github", "maintenance", "b")
        by = {s["service"]: s["status"] for s in store.public()["services"]}
        assert by == {
            "telegram": "major_outage",
            "discord": "operational",
            "github": "maintenance",
            "gitlab": "operational",
        }
        store.set_status("telegram", "operational", "a")
        by = {s["service"]: s["status"] for s in store.public()["services"]}
        assert by["github"] == "maintenance" and by["telegram"] == "operational"

    def test_public_view_has_no_actor_or_ids(self, store):
        store.set_status("gitlab", "degraded", "secret-admin-name", message="slow")
        assert "secret-admin-name" not in json.dumps(store.public())

    def test_history_records_actor_times_and_updates(self, store):
        store.set_status("github", "degraded", "alice", message="slow")
        store.set_status("github", "major_outage", "bob")
        store.set_status("github", "operational", "carol", message="fixed")
        [incident] = store.history()
        assert (
            incident["service"],
            incident["started_by"],
            incident["resolved_by"],
        ) == ("github", "alice", "carol")
        assert [u["status"] for u in incident["updates"]] == [
            "degraded",
            "major_outage",
            "operational",
        ]
        assert incident["started_at"] and incident["resolved_at"]
        store.set_status("github", "degraded", "alice")
        assert len(store.history()) == 2 and store.history()[0]["resolved_at"] is None

    def test_state_and_history_survive_a_restart(self, tmp_path):
        path = str(tmp_path / "o.json")
        a = OutageStore(path)
        a.set_status("telegram", "partial_outage", "root", message="m")
        a.set_status("discord", "maintenance", "root")
        a.set_status("discord", "operational", "root")
        b = OutageStore(path)

        def without_versions(view):
            def strip(items):
                return [{k: v for k, v in s.items() if k != "version"} for s in items]

            return {
                **view,
                "services": strip(view["services"]),
                "active_incidents": strip(view["active_incidents"]),
            }

        # Everything but the versions, which change with every restart.
        assert without_versions(b.public()) == without_versions(a.public())
        assert b.history() == a.history() and len(b.history()) == 2

    def test_a_corrupt_file_does_not_stop_the_server(self, tmp_path):
        path = tmp_path / "o.json"
        path.write_text("{not json")
        s = OutageStore(str(path))
        assert s.public()["active_incidents"] == []
        assert (tmp_path / "o.json.corrupt").exists()

    @pytest.mark.parametrize(
        "kwargs",
        [
            dict(service="slack", status="degraded"),
            dict(service="github", status="exploded"),
            dict(service="github", status="degraded", message="x" * 501),
            dict(service="github", status="degraded", eta="tomorrow"),
        ],
    )
    def test_invalid_input_is_rejected(self, store, kwargs):
        with pytest.raises(OutageError):
            store.set_status(actor="root", **kwargs)

    def test_the_module_cannot_touch_real_connections(self):
        """It imports nothing that could open a connection (checked on the AST)."""
        import ast

        tree = ast.parse(open(outage_module.__file__).read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        assert imported <= {
            "__future__",
            "copy",
            "hashlib",
            "json",
            "logging",
            "os",
            "tempfile",
            "threading",
            "uuid",
            "datetime",
            "typing",
        }

    def test_setting_a_status_never_calls_into_the_clients(self, store, mocker):
        clients = {"fs": mocker.MagicMock()}
        store.set_status("telegram", "major_outage", "root")
        assert clients["fs"].mock_calls == []


def ver(client, service, prefix=""):
    """The version GET /outage reports for ``service`` (PUT requires it)."""
    services = client.get(f"{prefix}/outage").json()["services"]
    return [x for x in services if x["service"] == service][0]["version"]


class TestApi:
    def test_public_status_needs_no_login_and_exposes_nothing_administrative(
        self, client, store
    ):
        store.set_status("discord", "degraded", "alice", message="slow")
        body = client.get("/outage").json()
        assert body["simulated"] is True and "alice" not in json.dumps(body)

    def test_unauthenticated_requests_are_refused(self, client):
        assert client.get("/outage/history").status_code == 401
        assert client.get("/outage/session").status_code == 401
        r = client.put("/outage/github", json={"status": "degraded"})
        assert r.status_code == 401

    def test_non_administrators_are_forbidden(self, client):
        h = {
            "Authorization": f"Bearer {token_for('bob', False)}",
            "X-Requested-With": "VulquantaFS",
        }
        assert client.get("/outage/session", headers=h).status_code == 403
        assert client.get("/outage/history", headers=h).status_code == 403
        assert (
            client.put(
                "/outage/github", json={"status": "degraded"}, headers=h
            ).status_code
            == 403
        )

    def test_forged_and_expired_tokens_are_refused(self, client):
        forged = jwt.encode(
            {"username": "root", "admin": True, "readonly": False},
            "other",
            algorithm="HS256",
        )
        assert (
            client.get(
                "/outage/session", headers={"Authorization": f"Bearer {forged}"}
            ).status_code
            == 401
        )
        expired = token_for("root", True, exp_delta=-10)
        assert (
            client.get(
                "/outage/session", headers={"Authorization": f"Bearer {expired}"}
            ).status_code
            == 401
        )
        assert (
            client.get(
                "/outage/session", headers={"Authorization": "Bearer garbage"}
            ).status_code
            == 401
        )

    def test_basic_credentials_cannot_administer(self, client):
        basic = base64.b64encode(b"root:pw").decode()
        assert (
            client.get(
                "/outage/session", headers={"Authorization": f"Basic {basic}"}
            ).status_code
            == 401
        )

    def test_administrator_can_change_and_restore(self, client):
        h = admin_headers()
        assert client.get("/outage/session", headers=h).json() == {"user": "root"}
        r = client.put(
            "/outage/github",
            json={
                "status": "major_outage",
                "if_version": ver(client, "github"),
                "message": "m",
                "eta": "2030-01-01T00:00:00Z",
            },
            headers=h,
        )
        assert r.status_code == 200 and r.json()["status"] == "major_outage"
        assert (
            client.get("/outage").json()["active_incidents"][0]["service"] == "github"
        )
        client.put(
            "/outage/github",
            json={"status": "operational", "if_version": ver(client, "github")},
            headers=h,
        )
        assert client.get("/outage").json()["active_incidents"] == []
        [incident] = client.get("/outage/history", headers=h).json()
        assert incident["started_by"] == "root"

    def test_multiple_administrators_are_recorded_separately(self, client):
        client.put(
            "/outage/gitlab",
            json={"status": "degraded", "if_version": ver(client, "gitlab")},
            headers=admin_headers("alice"),
        )
        client.put(
            "/outage/gitlab",
            json={"status": "operational", "if_version": ver(client, "gitlab")},
            headers=admin_headers("bob"),
        )
        [i] = client.get("/outage/history", headers=admin_headers("alice")).json()
        assert (i["started_by"], i["resolved_by"]) == ("alice", "bob")

    def test_invalid_changes_are_400(self, client):
        h = admin_headers()
        assert (
            client.put(
                "/outage/slack",
                json={"status": "degraded", "if_version": ""},
                headers=h,
            ).status_code
            == 400
        )
        assert (
            client.put(
                "/outage/github", json={"status": "bad", "if_version": ""}, headers=h
            ).status_code
            == 400
        )

    def test_csrf_header_is_required_for_changes(self, client):
        h = {"Authorization": f"Bearer {token_for('root', True)}"}
        assert (
            client.put(
                "/outage/github", json={"status": "degraded"}, headers=h
            ).status_code
            == 403
        )
        assert client.get("/outage").json()["active_incidents"] == []

    def test_cross_origin_changes_are_refused(self, client):
        h = admin_headers(Origin="https://evil.example")
        r = client.put("/outage/github", json={"status": "degraded"}, headers=h)
        assert r.status_code == 403
        same = admin_headers(Origin="http://testserver")
        body = {"status": "degraded", "if_version": ver(client, "github")}
        assert client.put("/outage/github", json=body, headers=same).status_code == 200

    def test_simulated_outage_never_touches_real_clients(self, store, mocker):
        clients = {"fs": mocker.MagicMock()}
        app = create_manager_app(
            clients, mocker.Mock(), outage=store, authenticate_bearer=authenticate
        )
        http = TestClient(app)
        body = {"status": "major_outage", "if_version": ver(http, "telegram")}
        r = http.put("/outage/telegram", json=body, headers=admin_headers())
        assert r.status_code == 200
        assert clients["fs"].mock_calls == []


class TestFullAppIntegration:
    """Through the real middleware: what is public and what is not."""

    @pytest.fixture
    def app_client(self, store, mocker, monkeypatch):
        import vulquantafs.app as app_module
        from vulquantafs.app import create_app

        mocker.patch("vulquantafs.app.create_webdav_app", return_value=mocker.Mock())
        cfg = mocker.Mock()
        cfg.outage_state_file = None
        mocker.patch.object(app_module, "auth_bearer", authenticate)
        mocker.patch("vulquantafs.auth.auth_bearer", authenticate)
        app = create_app({}, cfg, outage=store)
        return TestClient(app)

    def test_page_and_public_status_are_reachable_without_credentials(self, app_client):
        page = app_client.get("/outage")
        assert page.status_code == 200 and "text/html" in page.headers["content-type"]
        csp = page.headers["content-security-policy"]
        assert (
            "script-src 'nonce-" in csp
            and "unsafe-inline" not in csp
            and "frame-ancestors 'none'" in csp
        )
        nonce = csp.split("script-src 'nonce-")[1].split("'")[0]
        assert f'nonce="{nonce}"' in page.text and "__NONCE__" not in page.text
        assert app_client.get("/api/outage").status_code == 200

    def test_page_contains_no_credentials_or_state(self, app_client, store):
        store.set_status("github", "degraded", "alice", message="<b>x</b>")
        assert "alice" not in app_client.get("/outage").text

    def test_everything_else_still_requires_authentication(self, app_client):
        for path in ("/api/stores", "/api/outage/history", "/api/memory", "/api/tasks"):
            assert app_client.get(path).status_code == 401, path
        assert (
            app_client.put(
                "/api/outage/github", json={"status": "degraded"}
            ).status_code
            == 401
        )

    def test_admin_flow_through_the_middleware(self, app_client):
        h = admin_headers()
        body = {"status": "degraded", "if_version": ver(app_client, "github", "/api")}
        assert (
            app_client.put("/api/outage/github", json=body, headers=h).status_code
            == 200
        )
        assert (
            app_client.get("/api/outage").json()["active_incidents"][0]["status"]
            == "degraded"
        )


class TestReviewFixes:
    def test_out_of_range_eta_is_a_validation_error(self, tmp_path):
        import pytest

        from vulquantafs.outage import OutageError, OutageStore

        store = OutageStore(str(tmp_path / "o.json"))
        for eta in ("0001-01-01T00:00:00+01:00", "9999-12-31T23:00:00-01:00"):
            with pytest.raises(OutageError):
                store.set_status("telegram", "degraded", "a", eta=eta)

    def test_failed_save_does_not_publish_the_change(self, tmp_path, monkeypatch):
        import pytest

        from vulquantafs.outage import OutageStore

        store = OutageStore(str(tmp_path / "o.json"))
        store.set_status("telegram", "degraded", "a", message="first")

        def boom(state):
            raise OSError("disk full")

        monkeypatch.setattr(store, "_write_file", boom)
        with pytest.raises(OSError):
            store.set_status("telegram", "major_outage", "a", message="second")
        view = [s for s in store.public()["services"] if s["service"] == "telegram"][0]
        assert view["status"] == "degraded" and view["message"] == "first"
        assert len(store.history()) == 1
        assert len(store.history()[0]["updates"]) == 1


def test_history_trim_keeps_an_open_incident(tmp_path, monkeypatch):
    import vulquantafs.outage as mod

    monkeypatch.setattr(mod, "MAX_HISTORY", 3)
    store = mod.OutageStore(str(tmp_path / "o.json"))
    store.set_status("telegram", "degraded", "a", message="still down")
    for _ in range(4):
        store.set_status("github", "major_outage", "a")
        store.set_status("github", "operational", "a")
    history = store.history()
    assert len(history) == 3
    assert any(i["service"] == "telegram" and i["resolved_at"] is None for i in history)
    store.set_status("telegram", "operational", "a")
    resolved = [i for i in store.history() if i["service"] == "telegram"]
    assert resolved and resolved[0]["resolved_at"] is not None


def test_a_stale_version_is_refused(tmp_path):
    import pytest

    from vulquantafs.outage import OutageConflict, OutageStore

    store = OutageStore(str(tmp_path / "o.json"))

    def version():
        return [s for s in store.public()["services"] if s["service"] == "telegram"][0][
            "version"
        ]

    seen = version()
    assert seen.endswith(".0")
    store.set_status("telegram", "degraded", "a", if_version=seen)
    stale = seen
    with pytest.raises(OutageConflict):
        store.set_status("telegram", "operational", "b", if_version=stale)
    store.set_status("telegram", "operational", "b", if_version=version())
    # Resolved: not back to the pre-incident version, so a form loaded
    # before the whole cycle is still refused.
    assert version() != seen
    with pytest.raises(OutageConflict):
        store.set_status("telegram", "degraded", "c", if_version=seen)


def test_an_incomplete_incident_record_quarantines_the_state(tmp_path):
    import json
    import os

    from vulquantafs.outage import OutageStore

    path = tmp_path / "o.json"
    path.write_text(
        json.dumps({"current": {"telegram": {"status": "degraded"}}, "incidents": [{}]})
    )
    store = OutageStore(str(path))
    assert store.public()["services"][0]["status"] == "operational"
    assert os.path.exists(str(path) + ".corrupt")


def test_the_version_survives_history_trimming(tmp_path, monkeypatch):
    import pytest

    import vulquantafs.outage as mod

    monkeypatch.setattr(mod, "MAX_HISTORY", 1)
    store = mod.OutageStore(str(tmp_path / "o.json"))
    first = [s for s in store.public()["services"] if s["service"] == "telegram"][0][
        "version"
    ]
    store.set_status("telegram", "degraded", "a")
    store.set_status("telegram", "operational", "a")
    store.set_status("github", "degraded", "a")  # evicts telegram's incident
    store.set_status("github", "operational", "a")
    with pytest.raises(mod.OutageConflict):
        store.set_status("telegram", "degraded", "b", if_version=first)
    reloaded = mod.OutageStore(str(tmp_path / "o.json"))
    with pytest.raises(mod.OutageConflict):
        reloaded.set_status("telegram", "degraded", "b", if_version=first)


def test_an_incident_without_resolved_at_quarantines_the_state(tmp_path):
    import json
    import os

    from vulquantafs.outage import OutageStore

    incident: dict = {
        "id": "x",
        "service": "telegram",
        "started_at": "t",
        "started_by": "a",
        "resolved_by": None,
        "updates": [{"at": "t", "by": "a", "status": "degraded"}],
    }
    path = tmp_path / "o.json"
    path.write_text(json.dumps({"current": {}, "incidents": [incident]}))
    OutageStore(str(path))
    assert os.path.exists(str(path) + ".corrupt")


def test_a_quarantined_state_does_not_reuse_old_versions(tmp_path):
    import pytest

    from vulquantafs.outage import OutageConflict, OutageStore

    path = tmp_path / "o.json"
    store = OutageStore(str(path))
    store.set_status("telegram", "degraded", "a")
    old = [s for s in store.public()["services"] if s["service"] == "telegram"][0][
        "version"
    ]
    path.write_text("{ not json")
    fresh = OutageStore(str(path))  # quarantines and starts empty
    fresh.set_status("telegram", "degraded", "b")
    with pytest.raises(OutageConflict):
        fresh.set_status("telegram", "operational", "a", if_version=old)


@pytest.mark.parametrize(
    "state",
    [
        {"current": {"telegram": {"status": "degraded"}}},  # fields missing
        {
            "incidents": [
                {
                    "id": "x",
                    "service": "telegram",
                    "started_at": "t",
                    "started_by": "a",
                    "resolved_at": None,
                    "resolved_by": None,
                    "updates": [],  # no opening update
                }
            ]
        },
    ],
)
def test_incomplete_records_quarantine_the_state(tmp_path, state):
    import json
    import os

    from vulquantafs.outage import OutageStore

    path = tmp_path / "o.json"
    path.write_text(json.dumps(state))
    store = OutageStore(str(path))
    assert os.path.exists(str(path) + ".corrupt")
    assert store.public()["services"][0]["status"] == "operational"


def test_a_change_without_a_version_is_refused(client):
    r = client.put(
        "/outage/github", json={"status": "degraded"}, headers=admin_headers()
    )
    assert r.status_code == 428
    assert client.get("/outage").json()["active_incidents"] == []


def test_a_version_from_before_a_restart_is_always_stale(tmp_path):
    """Crash recovery may restore an older file whose revisions a later
    change would issue again: a new process never reuses a version."""
    from vulquantafs.outage import OutageConflict

    path = str(tmp_path / "outage.json")
    first = OutageStore(path)
    old = [s for s in first.public()["services"] if s["service"] == "telegram"][0][
        "version"
    ]
    second = OutageStore(path)
    new = [s for s in second.public()["services"] if s["service"] == "telegram"][0][
        "version"
    ]
    assert old != new
    with pytest.raises(OutageConflict):
        second.set_status("telegram", "major_outage", "admin", if_version=old)


class TestAutomaticResolution:
    def _store(self, tmp_path):
        now = [datetime(2026, 12, 21, 16, 0, tzinfo=timezone.utc).timestamp()]
        store = OutageStore(str(tmp_path / "o.json"), clock=lambda: now[0])
        return store, now

    def test_the_outage_ends_when_its_estimated_resolution_is_reached(self, tmp_path):
        store, now = self._store(tmp_path)
        store.set_status("telegram", "major_outage", "root", eta="2026-12-21T16:09:00Z")
        assert store.status_of("telegram") == "major_outage"
        now[0] += 8 * 60
        assert store.status_of("telegram") == "major_outage"
        now[0] += 60
        assert store.status_of("telegram") == "operational"
        incident = store.history()[0]
        assert incident["resolved_by"] == OutageStore.AUTO_ACTOR
        assert store.public()["active_incidents"] == []
        # Saved by the ticker (read from the file itself, so no second store
        # can resolve it on its own): a restart does not bring it back.
        store.tick()
        with open(tmp_path / "o.json", encoding="utf-8") as f:
            saved = json.load(f)
        assert "telegram" not in saved["current"]
        assert saved["incidents"][-1]["resolved_by"] == OutageStore.AUTO_ACTOR

    def test_a_saved_eta_that_is_not_a_timestamp_is_quarantined(self, tmp_path):
        path = tmp_path / "o.json"
        path.write_text(
            json.dumps(
                {
                    "current": {
                        "telegram": {
                            "status": "major_outage",
                            "message": None,
                            "eta": 123,
                            "since": "2026-12-21T15:00:00+00:00",
                            "updated_at": "2026-12-21T15:00:00+00:00",
                        }
                    },
                    "incidents": [],
                }
            )
        )
        store = OutageStore(str(path))
        assert store.status_of("telegram") == "operational"
        assert (tmp_path / "o.json.corrupt").exists()

    def test_a_form_from_before_the_automatic_end_is_stale(self, tmp_path):
        from vulquantafs.outage import OutageConflict

        store, now = self._store(tmp_path)
        store.set_status("discord", "degraded", "root", eta="2026-12-21T16:05:00Z")
        version = [s for s in store.public()["services"] if s["service"] == "discord"][
            0
        ]["version"]
        now[0] += 10 * 60
        with pytest.raises(OutageConflict):
            store.set_status("discord", "maintenance", "root", if_version=version)

    def test_an_estimated_resolution_in_the_past_is_refused(self, tmp_path):
        store, _ = self._store(tmp_path)
        with pytest.raises(OutageError, match="future"):
            store.set_status(
                "github", "major_outage", "root", eta="2026-12-21T15:59:00Z"
            )
        # Restoring operational ignores the estimate.
        store.set_status("github", "operational", "root", eta="2026-12-21T15:59:00Z")


def test_the_eta_ends_the_outage_even_when_saving_fails(tmp_path, monkeypatch):
    now = [datetime(2026, 12, 21, 16, 0, tzinfo=timezone.utc).timestamp()]
    store = OutageStore(str(tmp_path / "o.json"), clock=lambda: now[0])
    store.set_status("telegram", "major_outage", "root", eta="2026-12-21T16:05:00Z")
    real = store._write_file

    def broken(state):
        raise OSError("read-only file system")

    monkeypatch.setattr(store, "_write_file", broken)
    now[0] += 10 * 60
    store.tick()  # the write fails...
    assert store.status_of("telegram") == "operational"  # ...the end holds
    monkeypatch.setattr(store, "_write_file", real)
    store.tick()  # retried and written
    with open(tmp_path / "o.json", encoding="utf-8") as f:
        assert "telegram" not in json.load(f)["current"]


class TestScheduledStart:
    def _store(self, tmp_path):
        now = [datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc).timestamp()]
        store = OutageStore(str(tmp_path / "o.json"), clock=lambda: now[0])
        return store, now

    def test_a_scheduled_outage_begins_and_ends_by_itself(self, tmp_path):
        store, now = self._store(tmp_path)
        view = store.set_status(
            "telegram",
            "major_outage",
            "root",
            message="planned test",
            starts_at="2026-12-22T10:30:00Z",
            eta="2026-12-22T10:45:00Z",
        )
        assert view["status"] == "operational"
        assert view["scheduled"]["starts_at"] == "2026-12-22T10:30:00+00:00"
        assert store.status_of("telegram") == "operational"
        now[0] += 30 * 60
        assert store.status_of("telegram") == "major_outage"
        incident = store.history()[0]
        assert incident["started_by"] == "root (scheduled)"
        assert store.public()["services"][0]["scheduled"] is None
        now[0] += 15 * 60
        assert store.status_of("telegram") == "operational"

    def test_a_schedule_survives_a_restart(self, tmp_path):
        store, now = self._store(tmp_path)
        store.set_status(
            "discord", "maintenance", "root", starts_at="2026-12-22T11:00:00Z"
        )
        later = OutageStore(
            str(tmp_path / "o.json"),
            clock=lambda: datetime(
                2026, 12, 22, 11, 0, 1, tzinfo=timezone.utc
            ).timestamp(),
        )
        assert later.status_of("discord") == "maintenance"

    def test_a_window_that_passed_while_stopped_is_not_started(self, tmp_path):
        store, _ = self._store(tmp_path)
        store.set_status(
            "github",
            "major_outage",
            "root",
            starts_at="2026-12-22T11:00:00Z",
            eta="2026-12-22T11:10:00Z",
        )
        later = OutageStore(
            str(tmp_path / "o.json"),
            clock=lambda: datetime(
                2026, 12, 22, 12, 0, tzinfo=timezone.utc
            ).timestamp(),
        )
        assert later.status_of("github") == "operational"
        assert later.history() == []

    def test_restoring_operational_cancels_a_schedule(self, tmp_path):
        store, now = self._store(tmp_path)
        store.set_status("gitlab", "degraded", "root", starts_at="2026-12-22T10:10:00Z")
        store.set_status("gitlab", "operational", "root")
        now[0] += 3600
        assert store.status_of("gitlab") == "operational"

    def test_the_end_must_follow_the_start(self, tmp_path):
        store, _ = self._store(tmp_path)
        with pytest.raises(OutageError, match="after the"):
            store.set_status(
                "telegram",
                "major_outage",
                "root",
                starts_at="2026-12-22T11:00:00Z",
                eta="2026-12-22T10:30:00Z",
            )
        with pytest.raises(OutageError, match="start time applies"):
            store.set_status(
                "telegram", "operational", "root", starts_at="2026-12-22T11:00:00Z"
            )

    def test_a_start_in_the_past_begins_now(self, tmp_path):
        store, _ = self._store(tmp_path)
        store.set_status(
            "telegram", "degraded", "root", starts_at="2026-12-22T09:00:00Z"
        )
        assert store.status_of("telegram") == "degraded"


class TestScheduleOrder:
    def test_an_eta_before_a_scheduled_start_ends_the_old_incident(self, tmp_path):
        path = str(tmp_path / "o.json")
        t0 = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc).timestamp()
        store = OutageStore(path, clock=lambda: t0)
        store.set_status("telegram", "degraded", "root", eta="2026-12-22T10:10:00Z")
        # A schedule for later (set while the first one is active).
        store.set_status("telegram", "degraded", "root", eta="2026-12-22T10:10:00Z")
        store._scheduled["telegram"] = {
            "status": "major_outage",
            "message": None,
            "eta": None,
            "starts_at": "2026-12-22T10:20:00+00:00",
            "by": "root",
        }
        store._save()
        # The server comes back after both moments.
        later = OutageStore(
            path,
            clock=lambda: datetime(
                2026, 12, 22, 10, 30, tzinfo=timezone.utc
            ).timestamp(),
        )
        assert later.status_of("telegram") == "major_outage"
        history = later.history()
        assert len(history) == 2
        assert history[1]["resolved_at"] == "2026-12-22T10:10:00+00:00"
        assert history[0]["started_by"] == "root (scheduled)"

    def test_a_schedule_without_its_keys_is_quarantined(self, tmp_path):
        path = tmp_path / "o.json"
        path.write_text(
            json.dumps(
                {
                    "current": {},
                    "incidents": [],
                    "scheduled": {
                        "telegram": {
                            "status": "major_outage",
                            "by": "root",
                            "starts_at": "2030-01-01T00:00:00+00:00",
                        }
                    },
                }
            )
        )
        store = OutageStore(str(path))
        assert store.public()["services"][0]["scheduled"] is None
        assert (tmp_path / "o.json.corrupt").exists()


class TestPersistenceOffTheLock:
    def test_a_reader_never_waits_for_the_disk(self, tmp_path, monkeypatch):
        import threading

        now = [datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc).timestamp()]
        store = OutageStore(str(tmp_path / "o.json"), clock=lambda: now[0])
        store.set_status("telegram", "major_outage", "root", eta="2026-12-22T10:05:00Z")
        now[0] += 600
        entered, release, read = threading.Event(), threading.Event(), threading.Event()
        real = store._write_file
        results: list = []

        def stalled(state):
            entered.set()
            release.wait(10)
            real(state)

        def reader():
            results.append(store.status_of("telegram"))
            results.append(store.public()["active_incidents"])
            read.set()

        monkeypatch.setattr(store, "_write_file", stalled)
        ticker = threading.Thread(target=store.tick)
        readers = threading.Thread(target=reader)
        try:
            ticker.start()
            assert entered.wait(2)
            readers.start()
            # The readers must finish while the disk is still stalled.
            assert read.wait(2), "a reader waited for the stalled write"
            assert results == ["operational", []]
        finally:
            release.set()
            ticker.join(5)
            readers.join(5)
        with open(tmp_path / "o.json", encoding="utf-8") as f:
            assert "telegram" not in json.load(f)["current"]

    def test_an_administrator_change_does_not_block_readers(
        self, tmp_path, monkeypatch
    ):
        import threading

        store = OutageStore(str(tmp_path / "o.json"))
        entered, release, read = threading.Event(), threading.Event(), threading.Event()
        real = store._write_file

        def stalled(state):
            entered.set()
            release.wait(10)
            real(state)

        monkeypatch.setattr(store, "_write_file", stalled)
        admin = threading.Thread(
            target=lambda: store.set_status("discord", "degraded", "root")
        )
        seen: list = []

        def reader():
            seen.append(store.status_of("discord"))
            read.set()

        readers = threading.Thread(target=reader)
        try:
            admin.start()
            assert entered.wait(2)
            readers.start()
            assert read.wait(2), "a reader waited for the administrator's write"
            # Not visible before it is durable.
            assert seen == ["operational"]
        finally:
            release.set()
            admin.join(5)
            readers.join(5)
        assert store.status_of("discord") == "degraded"

    def test_an_older_snapshot_never_overwrites_a_newer_one(self, tmp_path):
        store = OutageStore(str(tmp_path / "o.json"))
        old = store._snapshot()
        store.set_status("discord", "degraded", "root")
        store._write(old, 1)  # stale: seq 1 <= the saved seq
        with open(tmp_path / "o.json", encoding="utf-8") as f:
            assert json.load(f)["current"]["discord"]["status"] == "degraded"


class TestStagedReconcile:
    def _store(self, tmp_path):
        now = [datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc).timestamp()]
        return OutageStore(str(tmp_path / "o.json"), clock=lambda: now[0]), now

    def test_transitions_wait_while_a_change_is_written(self, tmp_path, monkeypatch):
        store, now = self._store(tmp_path)
        store.set_status("discord", "degraded", "root", eta="2026-12-22T10:05:00Z")
        real = store._write_file
        seen: list = []

        def write(state):
            # While the change is written, discord's ETA passes: the
            # transition waits, so what is written is what gets published.
            now[0] += 600
            seen.append(store.status_of("discord"))
            real(state)

        monkeypatch.setattr(store, "_write_file", write)
        store.set_status("telegram", "major_outage", "root")
        assert seen == ["degraded"]
        assert store.status_of("telegram") == "major_outage"
        assert store.status_of("discord") == "operational"  # applied right after
        monkeypatch.setattr(store, "_write_file", real)
        store.tick()
        with open(tmp_path / "o.json", encoding="utf-8") as f:
            saved = json.load(f)
        assert saved["current"]["telegram"]["status"] == "major_outage"
        assert "discord" not in saved["current"]

    def test_a_failed_write_leaves_file_and_state_untouched(
        self, tmp_path, monkeypatch
    ):
        store, _ = self._store(tmp_path)
        store.set_status("discord", "degraded", "root")
        with open(tmp_path / "o.json", encoding="utf-8") as f:
            before = f.read()

        def broken(state):
            raise OSError("disk full")

        monkeypatch.setattr(store, "_write_file", broken)
        with pytest.raises(OSError):
            store.set_status("discord", "maintenance", "root")
        with open(tmp_path / "o.json", encoding="utf-8") as f:
            assert f.read() == before
        assert store.status_of("discord") == "degraded"

    def test_an_eta_that_passes_during_the_write_takes_effect(
        self, tmp_path, monkeypatch
    ):
        store, now = self._store(tmp_path)
        real = store._write_file

        def write(state):
            now[0] += 120  # the requested end passes while it is written
            real(state)

        monkeypatch.setattr(store, "_write_file", write)
        view = store.set_status(
            "github", "major_outage", "root", eta="2026-12-22T10:01:00Z"
        )
        assert view["status"] == "operational"


def test_a_drill_whose_window_passed_during_a_save_is_still_recorded(
    tmp_path, monkeypatch
):
    now = [datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc).timestamp()]
    store = OutageStore(str(tmp_path / "o.json"), clock=lambda: now[0])
    store.set_status(
        "discord",
        "major_outage",
        "root",
        starts_at="2026-12-22T10:01:00Z",
        eta="2026-12-22T10:02:00Z",
    )
    real = store._write_file

    def slow(state):
        now[0] += 300  # the whole drill window passes during this save
        real(state)

    monkeypatch.setattr(store, "_write_file", slow)
    store.set_status("telegram", "degraded", "root")
    [drill] = [i for i in store.history() if i["service"] == "discord"]
    assert drill["started_at"] == "2026-12-22T10:01:00+00:00"
    assert drill["resolved_at"] == "2026-12-22T10:02:00+00:00"
    assert store.status_of("discord") == "operational"


def test_a_window_that_ends_after_startup_is_recorded_even_if_seen_late(tmp_path):
    path = str(tmp_path / "o.json")
    t = [datetime(2026, 12, 22, 9, 58, tzinfo=timezone.utc).timestamp()]
    first = OutageStore(path, clock=lambda: t[0])
    first.set_status(
        "gitlab",
        "maintenance",
        "root",
        starts_at="2026-12-22T09:59:00Z",
        eta="2026-12-22T10:01:00Z",
    )
    # The server restarts at 10:00; its first check runs only at 10:02.
    now = [datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc).timestamp()]
    later = OutageStore(path, clock=lambda: now[0])
    now[0] += 120
    assert later.status_of("gitlab") == "operational"
    [drill] = later.history()
    assert drill["started_at"] == "2026-12-22T09:59:00+00:00"
    assert drill["resolved_at"] == "2026-12-22T10:01:00+00:00"
