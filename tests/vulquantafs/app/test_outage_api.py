import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from vulquantafs.app import create_app
from vulquantafs.config import Config
from vulquantafs.core.client import Client
from vulquantafs.utils.outage import PLATFORMS, registry


@pytest.fixture(autouse=True)
def clean_registry():
    registry.stop_all()
    yield
    registry.stop_all()


class TestOutageApi:
    @pytest.fixture
    def config(self):
        return Config.from_dict(
            {
                "telegram": {
                    "api_id": 1,
                    "api_hash": "h",
                    "bot": {"token": "t", "session_file": "bot.session"},
                    "private_file_channel": ["123456"],
                },
                "vulquantafs": {
                    "users": {
                        "admin": {"password": "pw", "readonly": False, "admin": True},
                        "writer": {"password": "pw", "readonly": False},
                        "viewer": {
                            "password": "pw",
                            "readonly": True,
                            "admin": True,
                        },
                    },
                    "metadata": {
                        "123456": {"name": "Test-Channel", "type": "pinned_message"}
                    },
                    "jwt": {"secret": "s", "algorithm": "HS256", "life": 3600},
                    "server": {"host": "0.0.0.0", "port": 8080},
                },
            }
        )

    @pytest.fixture
    def clients(self, mocker):
        return {"Test-Channel": mocker.Mock(spec=Client)}

    @pytest.fixture
    def client(self, mocker, config, clients):
        mocker.patch("vulquantafs.auth.bearer.config", config)
        mocker.patch("vulquantafs.app.create_webdav_app", return_value=FastAPI())
        return TestClient(create_app(clients, config))

    def token_for(self, client, username):
        response = client.post("/login", json={"username": username, "password": "pw"})
        assert response.status_code == 200
        return {"Authorization": f"Bearer {response.json()['token']}"}

    def test_outage_page_is_served_without_auth(self, client):
        response = client.get("/outage")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert b"Outage simulation" in response.content

    def test_status_starts_all_healthy(self, client):
        response = client.get("/api/outage", headers=self.token_for(client, "admin"))
        assert response.status_code == 200
        assert response.json() == {platform: None for platform in PLATFORMS}

    def test_start_and_stop_one_platform(self, client):
        headers = self.token_for(client, "admin")

        response = client.post(
            "/api/outage/telegram", json={"mode": "down"}, headers=headers
        )
        assert response.status_code == 200
        assert response.json()["mode"] == "down"

        response = client.get("/api/outage", headers=headers)
        assert response.json()["telegram"]["mode"] == "down"
        assert response.json()["discord"] is None

        response = client.delete("/api/outage/telegram", headers=headers)
        assert response.status_code == 200
        assert client.get("/api/outage", headers=headers).json()["telegram"] is None

    def test_stop_without_active_outage_is_404(self, client):
        headers = self.token_for(client, "admin")
        response = client.delete("/api/outage/telegram", headers=headers)
        assert response.status_code == 404

    def test_stop_all_lifts_every_outage(self, client):
        headers = self.token_for(client, "admin")
        for platform in ("telegram", "gitlab"):
            assert (
                client.post(
                    f"/api/outage/{platform}", json={"mode": "down"}, headers=headers
                ).status_code
                == 200
            )
        assert client.delete("/api/outage", headers=headers).status_code == 200
        assert client.get("/api/outage", headers=headers).json() == {
            platform: None for platform in PLATFORMS
        }

    def test_unknown_platform_is_404_and_unknown_mode_is_400(self, client):
        headers = self.token_for(client, "admin")
        assert (
            client.post(
                "/api/outage/irc", json={"mode": "down"}, headers=headers
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/outage/telegram", json={"mode": "offline"}, headers=headers
            ).status_code
            == 400
        )

    def test_slow_mode_reports_the_delay(self, client):
        headers = self.token_for(client, "admin")
        response = client.post(
            "/api/outage/github", json={"mode": "slow", "delay_s": 2.5}, headers=headers
        )
        assert response.status_code == 200
        assert response.json()["delay_s"] == 2.5

    def test_non_admin_user_is_rejected(self, client):
        headers = self.token_for(client, "writer")
        assert client.get("/api/outage", headers=headers).status_code == 403
        assert (
            client.post(
                "/api/outage/telegram", json={"mode": "down"}, headers=headers
            ).status_code
            == 403
        )
        assert client.delete("/api/outage", headers=headers).status_code == 403

    def test_readonly_admin_can_only_look(self, client):
        headers = self.token_for(client, "viewer")
        assert client.get("/api/outage", headers=headers).status_code == 200
        assert (
            client.post(
                "/api/outage/telegram", json={"mode": "down"}, headers=headers
            ).status_code
            == 403
        )

    def test_anonymous_requests_are_rejected(self, client):
        assert client.get("/api/outage").status_code == 401
