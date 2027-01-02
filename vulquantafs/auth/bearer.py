import functools
import hashlib
import hmac
import time
from typing import NotRequired, TypedDict

import jwt

from vulquantafs.config import get_config
from vulquantafs.errors import LoginFailed
from vulquantafs.passwords import verify_user

from .user import AdminUser, ReadonlyUser, User

config = get_config()
jwt_config = config.vulquantafs.jwt


class JWTPayload(TypedDict):
    username: str
    exp: int
    readonly: bool
    admin: NotRequired[bool]
    # Ties an admin token to the account it was issued for (name and
    # password), so a later account reusing the name does not inherit it.
    acct: NotRequired[str]


@functools.lru_cache(maxsize=256)
def _account_tag(username: str, password: str) -> str:
    # A slow key-derivation function, computed once per account and cached,
    # so a token never carries a cheap hash of the password.
    salt = f"{jwt_config.secret}\0{username}".encode()
    return hashlib.scrypt(
        password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=16
    ).hex()


def login(username: str, password: str) -> str:
    if not config.vulquantafs.users:
        return jwt.encode(
            dict(
                JWTPayload(
                    username="anonymous",
                    exp=int(time.time()) + jwt_config.life,
                    readonly=True,
                    admin=False,
                )
            ),
            key=jwt_config.secret,
            algorithm=jwt_config.algorithm,
        )
    if not username:
        raise LoginFailed("Anonymous login is disabled.")
    if verify_user(config.vulquantafs.users, username, password):
        user = config.vulquantafs.users[username]
        return jwt.encode(
            dict(
                JWTPayload(
                    username=username,
                    exp=int(time.time()) + jwt_config.life,
                    readonly=user.readonly,
                    admin=user.admin is True,
                    acct=_account_tag(username, user.password),
                )
            ),
            key=jwt_config.secret,
            algorithm=jwt_config.algorithm,
        )
    raise LoginFailed(f"No such user ({username}) or password incorrect.")


def authenticate(token: str) -> User:
    payload = jwt.decode(
        token, key=jwt_config.secret, algorithms=[jwt_config.algorithm]
    )

    username = payload["username"]
    # The claim alone does not make an admin: the user must still be an
    # administrator in the running config, so demoting or removing one (and
    # restarting) revokes the role even for unexpired tokens, and a new
    # account under the same name with another password does not inherit
    # it. Tokens issued
    # before admins existed carry no flag: never an admin.
    users = config.vulquantafs.users or {}
    current = users.get(username)
    if users and current is None:
        raise LoginFailed(f"The user {username} no longer exists.")
    same_account = current is not None and hmac.compare_digest(
        str(payload.get("acct", "")), _account_tag(username, current.password)
    )
    if current is not None and "acct" in payload and not same_account:
        raise LoginFailed(f"The password of {username} was changed.")
    # Without users, everybody is an anonymous reader, old tokens included.
    readonly = payload["readonly"] or current is None or current.readonly
    admin = (
        payload.get("admin") is True
        and same_account
        and current is not None
        and current.admin is True
        and not readonly
    )
    return (ReadonlyUser if readonly else AdminUser)(username, admin=admin)
