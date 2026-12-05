"""The /outage endpoints: admin-only switches for simulated downtime."""

import base64
import pytest
from fastapi.testclient import TestClient

from vulquantafs.app.manager.outage import create_outage_app
from vulquantafs.auth.user import AdminUser, ReadonlyUser
from vulquantafs.errors import LoginFailed
from vulquantafs.utils.outage import SERVICES, outage_switch


@pytest.fixture
def current_user():
    return {"user": AdminUser("root", admin=True)}


@pytest.fixture(autouse=True)
def authenticated(mocker, current_user):
    def basic(username, password):
        if password != "secret":
            raise LoginFailed("No such user or password is incorrect.")
        return current_user["user"]

    mocker.patch("vulquantafs.app.manager.outage.auth_basic", basic)
    mocker.patch(
        "vulquantafs.app.manager.outage.auth_bearer",
        lambda token: current_user["user"],
    )
    return current_user


@pytest.fixture(autouse=True)
def clean_switch():
    switch = outage_switch()
    for service in SERVICES:
        switch.set_down(service, False)
    yield switch
    for service in SERVICES:
        switch.set_down(service, False)


@pytest.fixture
def client():
    return TestClient(create_outage_app())


def basic_header(username="root", password="secret"):
    return {
        "Authorization": "Basic "
        + base64.b64encode(f"{username}:{password}".encode()).decode()
    }


def bearer_header():
    return {"Authorization": "Bearer some-token"}


class TestAuthentication:
    def test_without_credentials_the_page_is_refused(self, client):
        response = client.get("/")

        assert response.status_code == 401
        assert "WWW-Authenticate" in response.headers

    def test_wrong_password_is_refused(self, client):
        response = client.get("/status", headers=basic_header(password="wrong"))

        assert response.status_code == 401

    def test_a_non_admin_is_forbidden_everywhere(self, client, authenticated):
        authenticated["user"] = ReadonlyUser("jr", admin=False)

        assert client.get("/status", headers=bearer_header()).status_code == 403
        assert client.post("/telegram", headers=bearer_header()).status_code == 403
        assert client.delete("/telegram", headers=bearer_header()).status_code == 403
        assert client.get("/", headers=bearer_header()).status_code == 403

    def test_a_non_admin_write_user_is_forbidden_too(self, client, authenticated):
        authenticated["user"] = AdminUser("writer", admin=False)

        assert client.post("/discord", headers=bearer_header()).status_code == 403


class TestEndpoints:
    def test_status_lists_every_service_as_up(self, client):
        response = client.get("/status", headers=bearer_header())

        assert response.status_code == 200
        assert response.json() == {service: False for service in SERVICES}

    def test_post_takes_a_service_down_and_delete_lifts_it(self, client):
        down = client.post("/telegram", headers=bearer_header())
        assert down.status_code == 200
        assert down.json() == {"service": "telegram", "down": True}
        assert outage_switch().is_down("telegram")

        status = client.get("/status", headers=bearer_header())
        assert status.json()["telegram"] is True

        lifted = client.delete("/telegram", headers=bearer_header())
        assert lifted.status_code == 200
        assert lifted.json() == {"service": "telegram", "down": False}
        assert not outage_switch().is_down("telegram")

    def test_unknown_service_is_not_found(self, client):
        assert client.post("/smtp", headers=bearer_header()).status_code == 404
        assert client.delete("/smtp", headers=bearer_header()).status_code == 404

    def test_the_page_is_served_to_an_admin(self, client):
        response = client.get("/", headers=bearer_header())

        assert response.status_code == 200
        assert "Outage simulation" in response.text

    def test_bearer_and_basic_authentication_both_work(self, client):
        assert client.get("/status", headers=bearer_header()).status_code == 200
        assert client.get("/status", headers=basic_header()).status_code == 200
