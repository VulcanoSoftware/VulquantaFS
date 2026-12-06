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
    # Tokens minted before this field existed simply lack it.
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
                    readonly=bool(user.readonly),
                    admin=bool(user.admin),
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
    admin = bool(payload.get("admin", False))
    cls = ReadonlyUser if payload["readonly"] else AdminUser
    return cls(username, admin=admin)
