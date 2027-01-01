"""``/webdav`` without its last slash, which is what people type."""

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import vulquantafs.app as app_module


@pytest.fixture
def http(monkeypatch) -> TestClient:
    user = SimpleNamespace(username="alice", readonly=False)
    monkeypatch.setattr(app_module, "auth_basic", lambda name, password: user)
    config: Any = SimpleNamespace(
        outage_state_file=None, vulquantafs=SimpleNamespace(users={})
    )
    return TestClient(
        app_module.create_app({}, config),
        base_url="http://files.example.com",
        follow_redirects=False,
    )


@pytest.mark.parametrize("method", ["GET", "PROPFIND", "PUT"])
@pytest.mark.parametrize("path", ["/webdav", "/api"])
def test_the_redirect_names_no_scheme(http, method, path):
    """Behind an HTTPS proxy the server itself only sees ``http``."""
    response = http.request(method, f"{path}?a=b%20c", auth=("alice", "x"))

    assert response.status_code == 307
    assert response.headers["location"] == f"{path}/?a=b%20c"


def test_it_still_needs_a_login(http):
    assert http.request("PROPFIND", "/webdav").status_code == 401
