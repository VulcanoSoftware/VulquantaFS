import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, TypeVar

from vulquantafs.config import get_config
from vulquantafs.errors.vulquantafs import LoginFailed
from vulquantafs.passwords import is_slow, verify_user

from .user import AdminUser, ReadonlyUser, User

config = get_config()

T = TypeVar("T")

# Every Argon2 calculation takes its 64 MiB, so this also bounds the memory
# that a flood of wrong passwords can use.
_hashing = ThreadPoolExecutor(max_workers=2, thread_name_prefix="password")


def authenticate(username: str, password: str) -> User:
    if not config.vulquantafs.users:
        return ReadonlyUser("anonymous")
    if not username:
        raise LoginFailed("Anonymous login is disabled.")
    if verify_user(config.vulquantafs.users, username, password):
        user = config.vulquantafs.users[username]
        cls = ReadonlyUser if user.readonly else AdminUser
        return cls(username, admin=user.admin is True)
    raise LoginFailed(f"No such user ({username}) or password is incorrect.")


async def without_blocking(
    check: Callable[[str, str], T], username: str, password: str
) -> T:
    """``check(username, password)``, in a thread when it has to calculate a
    hash, so the transfers of everybody else go on meanwhile."""
    if not is_slow(config.vulquantafs.users or {}, username, password):
        return check(username, password)
    return await asyncio.get_running_loop().run_in_executor(
        _hashing, check, username, password
    )
