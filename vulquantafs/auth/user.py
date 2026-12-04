class User:
    readonly = True
    admin = False

    def __init__(self, username: str, admin: bool = False):
        self.username = username
        self.admin = admin


class ReadonlyUser(User):
    pass


class AdminUser(ReadonlyUser):
    readonly = False
