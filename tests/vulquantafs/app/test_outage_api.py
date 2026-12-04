"""Who may reach the outage page and its endpoints, through the whole app."""

import pytest
from fastapi.testclient import TestClient

from vulquantafs.app import create_app
from vulquantafs.config import UserConfig
from vulquantafs.utils.outage import registry

ADMIN = ("boss", "pw")
PLAIN = ("joe", "pw")
READONLY_ADMIN = ("auditor", "pw")


@pytest.fixture
def client(mocker):
    config = mocker.Mock()
    config.vulquantafs.users = {
        "boss": UserConfig(password="pw", readonly=False, admin=True),
        "joe": UserConfig(password="pw", readonly=False),
        "auditor": UserConfig(password="pw", readonly=True, admin=True),
    }
    config.vulquantafs.jwt.secret = "a-test-secret-of-sufficient-length-1234"
    config.vulquantafs.jwt.algorithm = "HS256"
    config.vulquantafs.jwt.life = 600
    mocker.patch("vulquantafs.auth.basic.config", config)
    mocker.patch("vulquantafs.auth.bearer.config", config)
    mocker.patch("vulquantafs.auth.bearer.jwt_config", config.vulquantafs.jwt)
    registry.stop_all()
    yield TestClient(create_app(mocker.MagicMock(), config))
    registry.stop_all()


def bearer(client, user):
    token = client.post(
        "/login", json={"username": user[0], "password": user[1]}
    ).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_the_page_is_public_but_only_for_get(client):
    page = client.get("/outage")
    assert page.status_code == 200
    assert "Outage simulation" in page.text
    assert client.delete("/outage").status_code == 401


@pytest.mark.parametrize("auth", ["bearer", "basic"])
def test_an_admin_controls_the_outages(client, auth):
    kwargs = {"headers": bearer(client, ADMIN)} if auth == "bearer" else {"auth": ADMIN}
    started = client.post("/api/outage/github", json={"mode": "down"}, **kwargs)
    assert started.status_code == 200
    assert client.get("/api/outage", **kwargs).json()["github"]["mode"] == "down"
    assert client.delete("/api/outage/github", **kwargs).status_code == 200
    assert client.delete("/api/outage/github", **kwargs).status_code == 404
    client.post("/api/outage/gitlab", json={}, **kwargs)
    assert client.delete("/api/outage", **kwargs).status_code == 200
    assert registry.get("gitlab") is None


def test_others_are_refused(client):
    assert client.get("/api/outage").status_code == 401
    assert client.get("/api/outage", auth=PLAIN).status_code == 403
    assert client.post("/api/outage/github", json={}, auth=PLAIN).status_code == 403
    # Read-only users cannot change anything, admin or not.
    assert (
        client.post("/api/outage/github", json={}, auth=READONLY_ADMIN).status_code
        == 403
    )
    assert registry.get("github") is None


@pytest.mark.parametrize(
    "path, body, status",
    [
        ("/api/outage/ftp", {"mode": "down"}, 404),
        ("/api/outage/github", {"mode": "gone"}, 400),
        ("/api/outage/github", {"mode": "slow", "delay_s": -3}, 400),
        ("/api/outage/github", {"mode": "slow", "delay_s": "inf"}, 400),
    ],
)
def test_bad_requests(client, path, body, status):
    assert client.post(path, json=body, auth=ADMIN).status_code == status
    assert registry.get("github") is None


@pytest.mark.parametrize("value", ["true", "false", 1, None])
def test_admin_must_be_a_real_boolean(value):
    with pytest.raises(ValueError, match="admin"):
        UserConfig.from_dict({"password": "x", "admin": value})
