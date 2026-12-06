"""The outage controls: admin-only endpoints, and the page that drives them.

The registry is module global on purpose -- an outage must survive the
request that started it -- so every test starts and ends from a clean
slate.
"""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vulquantafs.app import create_app
from vulquantafs.app.manager.app import create_manager_app
from vulquantafs.config import Config
from vulquantafs.core.client import Client
from vulquantafs.utils.outage import PLATFORMS, ActiveOutage, registry


@pytest.fixture(autouse=True)
def clean_registry():
    registry.stop_all()
    yield
    registry.stop_all()


@pytest.fixture
def mock_clients(mocker):
    client = mocker.Mock(spec=Client)
    client.store = mocker.Mock()
    client.store.key = "tg:123456"
    client.mirror_group = None
    return {"Test-Channel": client}


@pytest.fixture
def mock_config():
    return Config.from_dict(
        {
            "backends": {
                "telegram": {
                    "api_id": 1,
                    "api_hash": "h",
                    "bot": {"token": "t", "session_file": "bot.session"},
                }
            },
            "stores": {"tg-main": {"backend": "telegram", "channel": "123456"}},
            "filesystems": {"media": {"primary": "tg-main"}},
            "vulquantafs": {
                "users": {},
                "jwt": {"secret": "s", "algorithm": "HS256", "life": 3600},
                "server": {"host": "0.0.0.0", "port": 8080},
            },
        }
    )


def manager_client(mock_clients, mock_config, admin: bool = True) -> TestClient:
    """A manager app that believes the request arrived authenticated."""
    app = create_manager_app(mock_clients, mock_config)

    @app.middleware("http")
    async def inject_user(request, call_next):
        request.state.user = SimpleNamespace(admin=admin, readonly=False)
        return await call_next(request)

    return TestClient(app)


class TestOutageAdminGate:
    def test_a_request_without_a_user_is_refused(
        self, mock_clients, mock_config
    ) -> None:
        client = TestClient(create_manager_app(mock_clients, mock_config))

        response = client.get("/outage")

        assert response.status_code == 403
        assert response.json()["detail"] == "Admin access required"

    def test_a_plain_user_is_refused(self, mock_clients, mock_config) -> None:
        client = manager_client(mock_clients, mock_config, admin=False)

        assert client.get("/outage").status_code == 403
        assert client.post("/outage/telegram", json={"mode": "down"}).status_code == 403
        assert client.delete("/outage").status_code == 403

    def test_a_user_object_without_an_admin_flag_is_refused(
        self, mock_clients, mock_config
    ) -> None:
        app = create_manager_app(mock_clients, mock_config)

        @app.middleware("http")
        async def inject_user(request, call_next):
            request.state.user = SimpleNamespace(readonly=False)
            return await call_next(request)

        assert TestClient(app).get("/outage").status_code == 403

    def test_a_user_without_the_admin_flag_is_refused(
        self, mock_clients, mock_config
    ) -> None:
        app = create_manager_app(mock_clients, mock_config)

        @app.middleware("http")
        async def inject_user(request, call_next):
            request.state.user = SimpleNamespace(admin=None)
            return await call_next(request)

        assert TestClient(app).get("/outage").status_code == 403


class TestOutageEndpoints:
    def test_a_healthy_deployment_reports_nothing_active(
        self, mock_clients, mock_config
    ) -> None:
        response = manager_client(mock_clients, mock_config).get("/outage")

        assert response.status_code == 200
        assert response.json() == {platform: None for platform in PLATFORMS}

    def test_starting_an_outage_reports_it(self, mock_clients, mock_config) -> None:
        client = manager_client(mock_clients, mock_config)

        response = client.post("/outage/telegram", json={"mode": "down", "delay_s": 0})

        assert response.status_code == 200
        body = response.json()
        assert body["platform"] == "telegram"
        assert body["mode"] == "down"
        assert body["waiting"] == 0
        assert body["since"] > 0

    def test_a_started_outage_shows_in_the_status(
        self, mock_clients, mock_config
    ) -> None:
        client = manager_client(mock_clients, mock_config)
        client.post("/outage/discord", json={"mode": "silent"})

        status = client.get("/outage").json()

        assert status["discord"]["mode"] == "silent"
        assert status["telegram"] is None

    def test_a_slow_outage_keeps_its_delay(self, mock_clients, mock_config) -> None:
        client = manager_client(mock_clients, mock_config)

        response = client.post("/outage/github", json={"mode": "slow", "delay_s": 1.5})

        assert response.json()["delay_s"] == 1.5

    def test_a_second_start_replaces_the_first(self, mock_clients, mock_config) -> None:
        client = manager_client(mock_clients, mock_config)
        client.post("/outage/telegram", json={"mode": "down"})

        client.post("/outage/telegram", json={"mode": "slow", "delay_s": 2})

        status = client.get("/outage").json()
        assert status["telegram"]["mode"] == "slow"
        assert status["telegram"]["delay_s"] == 2.0

    def test_a_replaced_outage_releases_the_calls_it_held(
        self, mock_clients, mock_config
    ) -> None:
        client = manager_client(mock_clients, mock_config)
        client.post("/outage/telegram", json={"mode": "silent"})
        held = registry.get("telegram")
        assert isinstance(held, ActiveOutage)

        client.post("/outage/telegram", json={"mode": "down"})

        assert held.release.is_set()

    def test_lifting_one_outage_leaves_the_others(
        self, mock_clients, mock_config
    ) -> None:
        client = manager_client(mock_clients, mock_config)
        client.post("/outage/telegram", json={"mode": "down"})
        client.post("/outage/gitlab", json={"mode": "down"})

        response = client.delete("/outage/telegram")

        assert response.status_code == 200
        assert response.json()["message"] == "Outage for 'telegram' lifted"
        status = client.get("/outage").json()
        assert status["telegram"] is None
        assert status["gitlab"]["mode"] == "down"

    def test_lifting_an_outage_twice_is_a_404(self, mock_clients, mock_config) -> None:
        client = manager_client(mock_clients, mock_config)

        response = client.delete("/outage/telegram")

        assert response.status_code == 404
        assert response.json()["detail"] == "No active outage for 'telegram'"

    def test_lifting_everything_clears_the_registry(
        self, mock_clients, mock_config
    ) -> None:
        client = manager_client(mock_clients, mock_config)
        client.post("/outage/telegram", json={"mode": "down"})
        client.post("/outage/discord", json={"mode": "silent"})

        response = client.delete("/outage")

        assert response.status_code == 200
        assert response.json()["message"] == "All outages lifted"
        assert client.get("/outage").json() == {
            platform: None for platform in PLATFORMS
        }

    def test_lifting_everything_is_harmless_when_nothing_is_active(
        self, mock_clients, mock_config
    ) -> None:
        response = manager_client(mock_clients, mock_config).delete("/outage")

        assert response.status_code == 200


class TestOutageValidation:
    def test_an_unknown_platform_is_a_404(self, mock_clients, mock_config) -> None:
        client = manager_client(mock_clients, mock_config)

        response = client.post("/outage/myspace", json={"mode": "down"})

        assert response.status_code == 404
        assert "Unknown platform 'myspace'" in response.json()["detail"]

    def test_lifting_an_unknown_platform_is_a_404(
        self, mock_clients, mock_config
    ) -> None:
        client = manager_client(mock_clients, mock_config)

        response = client.delete("/outage/myspace")

        assert response.status_code == 404

    def test_an_unknown_mode_is_a_400(self, mock_clients, mock_config) -> None:
        client = manager_client(mock_clients, mock_config)

        response = client.post("/outage/telegram", json={"mode": "meltdown"})

        assert response.status_code == 400
        assert "meltdown" in response.json()["detail"]
        assert registry.get("telegram") is None

    def test_a_negative_delay_is_a_400(self, mock_clients, mock_config) -> None:
        client = manager_client(mock_clients, mock_config)

        response = client.post("/outage/telegram", json={"mode": "slow", "delay_s": -1})

        assert response.status_code == 400
        assert registry.get("telegram") is None

    def test_a_mode_is_optional_and_defaults_to_silent(
        self, mock_clients, mock_config
    ) -> None:
        client = manager_client(mock_clients, mock_config)

        response = client.post("/outage/telegram", json={})

        assert response.status_code == 200
        assert response.json()["mode"] == "silent"


class TestMountedEndpoints:
    """The same controls behind the real authentication, under ``/api``."""

    @pytest.fixture
    def app(self, mocker, mock_clients, mock_config) -> FastAPI:
        mocker.patch(
            "vulquantafs.app.create_manager_app",
            side_effect=lambda clients, config, **kwargs: create_manager_app(
                clients, config
            ),
        )
        mocker.patch("vulquantafs.app.create_webdav_app", return_value=FastAPI())
        return create_app(mock_clients, mock_config)

    def test_the_outage_page_is_served_without_authentication(self, app) -> None:
        response = TestClient(app).get("/outage")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert '"/api" + path' in response.text

    def test_the_page_holds_no_credentials(self, app) -> None:
        body = TestClient(app).get("/outage").text

        assert "sessionStorage" in body
        assert "password" in body
        assert "jwt_secret" not in body

    def test_a_request_without_credentials_gets_a_401(self, app) -> None:
        assert TestClient(app).get("/api/outage").status_code == 401

    def test_a_plain_user_gets_a_403(self, app, mocker) -> None:
        mocker.patch(
            "vulquantafs.app.auth_basic",
            return_value=SimpleNamespace(admin=False, readonly=False),
        )
        client = TestClient(app)

        response = client.get("/api/outage", auth=("bob", "pw"))

        assert response.status_code == 403

    def test_an_admin_reaches_the_registry(self, app, mocker) -> None:
        mocker.patch(
            "vulquantafs.app.auth_basic",
            return_value=SimpleNamespace(admin=True, readonly=False),
        )
        client = TestClient(app)

        response = client.post(
            "/api/outage/telegram", json={"mode": "down"}, auth=("root", "pw")
        )

        assert response.status_code == 200
        assert response.json()["mode"] == "down"

    def test_a_readonly_admin_is_stopped_by_the_write_check(self, app, mocker) -> None:
        mocker.patch(
            "vulquantafs.app.auth_basic",
            return_value=SimpleNamespace(admin=True, readonly=True),
        )
        client = TestClient(app)

        response = client.post(
            "/api/outage/telegram", json={"mode": "down"}, auth=("root", "pw")
        )

        assert response.status_code == 403
        # Reading is allowed: the state is what an operator checks first.
        assert client.get("/api/outage", auth=("root", "pw")).status_code == 200

    def test_a_bearer_token_carries_the_admin_flag_too(self, app, mocker) -> None:
        mocker.patch(
            "vulquantafs.app.auth_bearer",
            return_value=SimpleNamespace(admin=True, readonly=False),
        )
        client = TestClient(app)

        response = client.get("/api/outage", headers={"Authorization": "Bearer token"})

        assert response.status_code == 200

    def test_login_hands_out_a_token(self, app, mocker) -> None:
        mocker.patch("vulquantafs.app.login_bearer", return_value="signed-token")

        response = TestClient(app).post(
            "/login", json={"username": "root", "password": "pw"}
        )

        assert response.status_code == 200
        assert response.json()["token"]
