class User:
    readonly = True
    admin = False

    def __init__(self, username: str, admin: bool = False):
        self.username = username
        # Admin users may call the privileged manager endpoints (the
        # outage simulation among them) whatever their readonly flag says.
        self.admin = admin


class ReadonlyUser(User):
    pass


class AdminUser(ReadonlyUser):
    readonly = False
