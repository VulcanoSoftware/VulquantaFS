import hashlib
import hmac
import time
from typing import NotRequired, TypedDict

import jwt

from vulquantafs.config import get_config
from vulquantafs.errors import LoginFailed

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


def _account_tag(username: str, password: str) -> str:
    message = f"{username}\0{password}".encode()
    secret = str(jwt_config.secret).encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()[:32]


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
    if (user := config.vulquantafs.users.get(username)) and user.password == password:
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
    cls = ReadonlyUser if payload["readonly"] else AdminUser
    # The claim alone does not make an admin: the user must still be an
    # administrator in the running config, so demoting or removing one (and
    # restarting) revokes the role even for unexpired tokens, and a new
    # account under the same name with another password does not inherit
    # it. Tokens issued
    # before admins existed carry no flag: never an admin.
    current = (config.vulquantafs.users or {}).get(username)
    admin = (
        payload.get("admin") is True
        and current is not None
        and current.admin is True
        and not current.readonly
        and hmac.compare_digest(
            str(payload.get("acct", "")), _account_tag(username, current.password)
        )
    )
    return cls(username, admin=admin)
