import pytest
from vulquantafs.errors.vulquantafs import LoginFailed


class TestBasicAuth:
    def test_authenticate_no_users_returns_anonymous(self, mocker):
        mock_config = mocker.patch("vulquantafs.auth.basic.config")
        from vulquantafs.auth.basic import authenticate
        from vulquantafs.auth.user import ReadonlyUser

        mock_config.vulquantafs.users = None

        user = authenticate("any_user", "any_password")

        assert isinstance(user, ReadonlyUser)
        assert user.username == "anonymous"

    def test_authenticate_no_username_raises_error(self, mocker):
        mock_config = mocker.patch("vulquantafs.auth.basic.config")
        from vulquantafs.auth.basic import authenticate

        mock_user_config = mocker.Mock()
        mock_config.vulquantafs.users = {"test": mock_user_config}

        with pytest.raises(LoginFailed, match="Anonymous login is disabled"):
            authenticate("", "password")

    def test_authenticate_valid_admin_user(self, mocker):
        mock_config = mocker.patch("vulquantafs.auth.basic.config")
        from vulquantafs.auth.basic import authenticate
        from vulquantafs.auth.user import AdminUser

        mock_user_config = mocker.Mock()
        mock_user_config.password = "correct_password"
        mock_user_config.readonly = False
        mock_config.vulquantafs.users = {"admin": mock_user_config}

        user = authenticate("admin", "correct_password")

        assert isinstance(user, AdminUser)
        assert user.username == "admin"
        assert user.readonly is False

    def test_authenticate_valid_readonly_user(self, mocker):
        mock_config = mocker.patch("vulquantafs.auth.basic.config")
        from vulquantafs.auth.basic import authenticate
        from vulquantafs.auth.user import ReadonlyUser

        mock_user_config = mocker.Mock()
        mock_user_config.password = "correct_password"
        mock_user_config.readonly = True
        mock_config.vulquantafs.users = {"readonly": mock_user_config}

        user = authenticate("readonly", "correct_password")

        assert isinstance(user, ReadonlyUser)
        assert user.username == "readonly"
        assert user.readonly is True

    def test_authenticate_invalid_username(self, mocker):
        mock_config = mocker.patch("vulquantafs.auth.basic.config")
        from vulquantafs.auth.basic import authenticate

        mock_user_config = mocker.Mock()
        mock_user_config.password = "correct_password"
        mock_config.vulquantafs.users = {"valid_user": mock_user_config}

        with pytest.raises(
            LoginFailed,
            match="No such user \\(invalid_user\\) or password is incorrect",
        ):
            authenticate("invalid_user", "any_password")

    def test_authenticate_invalid_password(self, mocker):
        mock_config = mocker.patch("vulquantafs.auth.basic.config")
        from vulquantafs.auth.basic import authenticate

        mock_user_config = mocker.Mock()
        mock_user_config.password = "correct_password"
        mock_config.vulquantafs.users = {"valid_user": mock_user_config}

        with pytest.raises(
            LoginFailed, match="No such user \\(valid_user\\) or password is incorrect"
        ):
            authenticate("valid_user", "wrong_password")


class TestBasicAdminFlag:
    def _config(self, mocker, **user):
        mock_config = mocker.patch("vulquantafs.auth.basic.config")
        mock_user_config = mocker.Mock()
        mock_user_config.password = user.pop("password", "pw")
        mock_user_config.readonly = user.pop("readonly", False)
        mock_user_config.admin = user.pop("admin", False)
        mock_config.vulquantafs.users = {"alice": mock_user_config}
        return mock_config

    def test_a_configured_admin_is_an_admin_user(self, mocker):
        self._config(mocker, admin=True)
        from vulquantafs.auth.basic import authenticate

        user = authenticate("alice", "pw")

        assert user.admin is True
        assert user.readonly is False

    def test_a_configured_user_is_not_an_admin(self, mocker):
        self._config(mocker)
        from vulquantafs.auth.basic import authenticate

        assert authenticate("alice", "pw").admin is False

    def test_a_readonly_admin_keeps_both_flags(self, mocker):
        self._config(mocker, readonly=True, admin=True)
        from vulquantafs.auth.basic import authenticate

        user = authenticate("alice", "pw")

        assert user.readonly is True and user.admin is True

    def test_the_anonymous_fallback_is_never_an_admin(self, mocker):
        mock_config = mocker.patch("vulquantafs.auth.basic.config")
        mock_config.vulquantafs.users = {}
        from vulquantafs.auth.basic import authenticate

        user = authenticate("anyone", "anything")

        assert user.readonly is True
        assert user.admin is False
