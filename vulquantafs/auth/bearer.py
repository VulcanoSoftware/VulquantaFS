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
    # restarting) revokes the role even for unexpired tokens. Tokens issued
    # before admins existed carry no flag: never an admin.
    current = (config.vulquantafs.users or {}).get(username)
    admin = (
        payload.get("admin") is True
        and current is not None
        and current.admin is True
        and not current.readonly
    )
    return cls(username, admin=admin)
