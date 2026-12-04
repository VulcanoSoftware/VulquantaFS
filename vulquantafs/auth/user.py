class User:
    readonly = True

    def __init__(self, username: str, admin: bool = False):
        self.username = username
        # May use the administrative endpoints (the outage simulation).
        self.admin = admin


class ReadonlyUser(User):
    pass


class AdminUser(ReadonlyUser):
    readonly = False
