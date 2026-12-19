import time

import jwt
import pytest

from vulquantafs.auth import basic, bearer
from vulquantafs.config import UserConfig


@pytest.fixture
def users(monkeypatch):
    users = {
        "root": UserConfig("pw", False, True),
        "bob": UserConfig("pw", False, False),
        "viewer": UserConfig("pw", True, False),
    }
    for mod in (basic, bearer):
        monkeypatch.setattr(mod.config.vulquantafs, "users", users)
    return users


def test_the_token_carries_the_admin_flag(users):
    claims = lambda n: jwt.decode(
        bearer.login(n, "pw"),
        key=bearer.jwt_config.secret,
        algorithms=[bearer.jwt_config.algorithm],
    )
    assert claims("root")["admin"] is True
    assert claims("bob")["admin"] is False and claims("viewer")["admin"] is False


def test_authenticate_restores_it_and_old_tokens_are_never_admin(users):
    assert bearer.authenticate(bearer.login("root", "pw")).admin is True
    assert bearer.authenticate(bearer.login("bob", "pw")).admin is False
    old = jwt.encode(
        {"username": "root", "exp": int(time.time()) + 60, "readonly": False},
        bearer.jwt_config.secret,
        algorithm=bearer.jwt_config.algorithm,
    )
    assert bearer.authenticate(old).admin is False


def test_basic_auth_carries_it_too(users):
    assert basic.authenticate("root", "pw").admin is True
    assert basic.authenticate("bob", "pw").admin is False


def test_demoting_or_removing_an_admin_revokes_an_unexpired_token(users):
    token = bearer.login("root", "pw")
    users["root"] = UserConfig("pw", False, False)  # demoted
    assert bearer.authenticate(token).admin is False
    del users["root"]  # removed
    assert bearer.authenticate(token).admin is False


def test_a_new_account_reusing_the_name_does_not_revive_an_old_token(users):
    token = bearer.login("root", "pw")
    del users["root"]
    users["root"] = UserConfig("other-pw", False, True)  # successor admin
    assert bearer.authenticate(token).admin is False
    assert bearer.authenticate(bearer.login("root", "other-pw")).admin is True
