from vulquantafs.config import get_config
from vulquantafs.errors.vulquantafs import LoginFailed

from .user import AdminUser, ReadonlyUser, User

config = get_config()


def authenticate(username: str, password: str) -> User:
    if not config.vulquantafs.users:
        return ReadonlyUser("anonymous")
    if not username:
        raise LoginFailed("Anonymous login is disabled.")
    if (user := config.vulquantafs.users.get(username)) and user.password == password:
        if user.readonly:
            return ReadonlyUser(username, admin=user.admin)
        return AdminUser(username, admin=user.admin)
    raise LoginFailed(f"No such user ({username}) or password is incorrect.")
