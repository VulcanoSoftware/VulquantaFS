class User:
    readonly = True
    # Whether the user may use the administrator-only manager endpoints.
    # (Not to be confused with ``AdminUser`` below, which is a user that may
    # *write*; being an administrator is configured with ``users.<n>.admin``.)
    admin = False

    def __init__(self, username: str, admin: bool = False):
        self.username = username
        self.admin = admin


class ReadonlyUser(User):
    pass


class AdminUser(ReadonlyUser):
    readonly = False
