from vulquantafs.auth.user import User, ReadonlyUser, AdminUser


class TestUser:
    def test_user_init(self):
        user = User("testuser")
        assert user.username == "testuser"
        assert user.readonly is True

    def test_readonly_user_init(self):
        user = ReadonlyUser("readonly_user")
        assert user.username == "readonly_user"
        assert user.readonly is True

    def test_admin_user_init(self):
        user = AdminUser("admin_user")
        assert user.username == "admin_user"
        assert user.readonly is False

    def test_user_inheritance(self):
        readonly_user = ReadonlyUser("test")
        admin_user = AdminUser("test")

        assert isinstance(readonly_user, User)
        assert isinstance(admin_user, ReadonlyUser)
        assert isinstance(admin_user, User)


class TestAdminFlag:
    def test_a_user_is_not_an_admin_by_default(self):
        assert User("someone").admin is False
        assert ReadonlyUser("someone").admin is False
        assert AdminUser("someone").admin is False

    def test_a_readonly_admin_is_possible(self):
        user = ReadonlyUser("ops", admin=True)

        assert user.readonly is True
        assert user.admin is True

    def test_a_writing_admin_is_possible(self):
        user = AdminUser("ops", admin=True)

        assert user.readonly is False
        assert user.admin is True

    def test_a_plain_user_can_be_given_admin_without_write_access(self):
        user = User("ops", admin=True)

        assert user.readonly is True and user.admin is True

    def test_the_flag_is_per_instance(self):
        first = ReadonlyUser("a", admin=True)
        second = ReadonlyUser("b")

        assert first.admin is True
        assert second.admin is False
