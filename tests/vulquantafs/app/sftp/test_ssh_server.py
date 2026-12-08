import asyncio

import pytest

from vulquantafs.app.sftp.server import (
    MAX_SESSIONS,
    USER_INFO_KEY,
    SessionGate,
    TGFSSSHServer,
)
from vulquantafs.auth.user import AdminUser, ReadonlyUser
from vulquantafs.errors.vulquantafs import LoginFailed


def build_config(mocker, users=None, authorized_keys_dir=None):
    config = mocker.Mock()
    config.vulquantafs.users = users if users is not None else {}
    config.vulquantafs.sftp.authorized_keys_dir = authorized_keys_dir
    return config


def build_server(mocker, config):
    server = TGFSSSHServer(config)
    conn = mocker.Mock()
    conn.get_extra_info = mocker.Mock(return_value=("10.0.0.1", 1234))
    server.connection_made(conn)
    return server, conn


class TestSessionGate:
    def test_counts_sessions_up_to_the_cap(self):
        gate = SessionGate(limit=2)

        assert gate.try_enter() is True
        assert gate.try_enter() is True
        assert gate.try_enter() is False

    def test_a_departed_session_frees_its_slot(self):
        gate = SessionGate(limit=1)

        assert gate.try_enter() is True
        assert gate.try_enter() is False

        gate.leave()
        assert gate.try_enter() is True

    def test_leaving_more_than_entered_stays_at_zero(self):
        gate = SessionGate(limit=1)

        gate.leave()
        assert gate.try_enter() is True
        gate.leave()
        gate.leave()

        assert gate.try_enter() is True

    def test_the_default_cap_is_the_module_constant(self):
        gate = SessionGate()

        for _ in range(MAX_SESSIONS):
            assert gate.try_enter() is True

        assert gate.try_enter() is False

    def test_the_factory_leaves_the_refusal_to_connection_made(self, mocker):
        from vulquantafs.app.sftp import server as server_module

        gate = mocker.Mock(spec=SessionGate)
        mocker.patch.object(server_module, "SessionGate", return_value=gate)
        factory = server_module.make_server_factory(mocker.Mock())

        factory()
        gate.try_enter.assert_not_called()

    def test_a_connection_at_the_cap_is_closed_instead_of_hanging(self, mocker):
        from vulquantafs.app.sftp import server as server_module

        gate = mocker.Mock(spec=SessionGate)
        gate.try_enter.return_value = False
        gate.limit = 32
        mocker.patch.object(server_module, "SessionGate", return_value=gate)
        server = server_module.make_server_factory(mocker.Mock())()
        conn = mocker.Mock()

        server.connection_made(conn)

        conn.close.assert_called_once_with()

    def test_a_connection_under_memory_pressure_is_closed_instead_of_hanging(
        self, mocker
    ):
        from vulquantafs.app.sftp import server as server_module

        mocker.patch.object(server_module, "memory_admits", return_value=False)
        gate = mocker.Mock(spec=SessionGate)
        mocker.patch.object(server_module, "SessionGate", return_value=gate)
        server = server_module.make_server_factory(mocker.Mock())()
        conn = mocker.Mock()

        server.connection_made(conn)

        conn.close.assert_called_once_with()

    def test_a_refused_connection_under_memory_pressure_never_takes_a_slot(
        self, mocker
    ):
        from vulquantafs.app.sftp import server as server_module

        mocker.patch.object(server_module, "memory_admits", return_value=False)
        gate = mocker.Mock(spec=SessionGate)
        mocker.patch.object(server_module, "SessionGate", return_value=gate)
        server = server_module.make_server_factory(mocker.Mock())()
        server.connection_made(mocker.Mock())

        server.connection_lost(None)

        gate.try_enter.assert_not_called()
        gate.leave.assert_not_called()

    def test_a_lost_connection_frees_its_slot_again(self, mocker):
        from vulquantafs.app.sftp import server as server_module

        gate = mocker.Mock(spec=SessionGate)
        gate.try_enter.return_value = True
        mocker.patch.object(server_module, "SessionGate", return_value=gate)
        server = server_module.make_server_factory(mocker.Mock())()
        server.connection_made(mocker.Mock())

        server.connection_lost(None)

        gate.leave.assert_called_once_with()

    def test_a_refused_connection_never_takes_a_slot_back(self, mocker):
        from vulquantafs.app.sftp import server as server_module

        gate = mocker.Mock(spec=SessionGate)
        gate.try_enter.return_value = False
        gate.limit = 32
        mocker.patch.object(server_module, "SessionGate", return_value=gate)
        server = server_module.make_server_factory(mocker.Mock())()
        server.connection_made(mocker.Mock())

        server.connection_lost(None)

        gate.leave.assert_not_called()


def remembered_user(conn):
    conn.set_extra_info.assert_called_once()
    return conn.set_extra_info.call_args.kwargs[USER_INFO_KEY]


class TestBeginAuth:
    def test_requires_auth_when_users_are_configured(self, mocker):
        server, _ = build_server(
            mocker, build_config(mocker, users={"admin": mocker.Mock()})
        )

        assert server.begin_auth("admin") is True

    def test_grants_anonymous_readonly_access_without_users(self, mocker):
        server, conn = build_server(mocker, build_config(mocker, users={}))

        assert server.begin_auth("whoever") is False
        assert remembered_user(conn).readonly is True


class TestPasswordAuth:
    def test_is_offered(self, mocker):
        server, _ = build_server(mocker, build_config(mocker))

        assert server.password_auth_supported() is True

    def test_accepts_a_valid_password(self, mocker):
        mocker.patch(
            "vulquantafs.app.sftp.server.authenticate", return_value=AdminUser("admin")
        )
        server, conn = build_server(mocker, build_config(mocker))

        assert server.validate_password("admin", "secret") is True
        assert remembered_user(conn).username == "admin"

    def test_rejects_a_wrong_password(self, mocker):
        mocker.patch(
            "vulquantafs.app.sftp.server.authenticate", side_effect=LoginFailed("nope")
        )
        server, conn = build_server(mocker, build_config(mocker))

        assert server.validate_password("admin", "wrong") is False
        conn.set_extra_info.assert_not_called()

    def test_carries_the_readonly_flag(self, mocker):
        mocker.patch(
            "vulquantafs.app.sftp.server.authenticate",
            return_value=ReadonlyUser("viewer"),
        )
        server, conn = build_server(mocker, build_config(mocker))

        assert server.validate_password("viewer", "secret") is True
        assert remembered_user(conn).readonly is True


class TestPublicKeyAuth:
    @pytest.fixture
    def key(self):
        import asyncssh

        return asyncssh.generate_private_key("ssh-ed25519")

    def test_is_not_offered_without_a_directory(self, mocker):
        server, _ = build_server(mocker, build_config(mocker))

        assert server.public_key_auth_supported() is False

    def test_is_offered_with_a_directory(self, mocker, tmp_path):
        server, _ = build_server(
            mocker, build_config(mocker, authorized_keys_dir=str(tmp_path))
        )

        assert server.public_key_auth_supported() is True

    def test_accepts_a_listed_key(self, mocker, tmp_path, key):
        (tmp_path / "admin").write_text(key.export_public_key().decode())
        config = build_config(
            mocker,
            users={"admin": mocker.Mock(readonly=False)},
            authorized_keys_dir=str(tmp_path),
        )
        server, conn = build_server(mocker, config)

        assert server.validate_public_key("admin", key.convert_to_public()) is True
        assert remembered_user(conn).readonly is False

    def test_rejects_an_unlisted_key(self, mocker, tmp_path, key):
        import asyncssh

        (tmp_path / "admin").write_text(key.export_public_key().decode())
        config = build_config(
            mocker,
            users={"admin": mocker.Mock(readonly=False)},
            authorized_keys_dir=str(tmp_path),
        )
        server, conn = build_server(mocker, config)

        other = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()
        assert server.validate_public_key("admin", other) is False
        conn.set_extra_info.assert_not_called()

    def test_rejects_a_user_missing_from_the_config(self, mocker, tmp_path, key):
        (tmp_path / "ghost").write_text(key.export_public_key().decode())
        config = build_config(mocker, users={}, authorized_keys_dir=str(tmp_path))
        server, _ = build_server(mocker, config)

        assert server.validate_public_key("ghost", key.convert_to_public()) is False

    def test_rejects_a_user_without_a_key_file(self, mocker, tmp_path, key):
        config = build_config(
            mocker,
            users={"admin": mocker.Mock(readonly=False)},
            authorized_keys_dir=str(tmp_path),
        )
        server, _ = build_server(mocker, config)

        assert server.validate_public_key("admin", key.convert_to_public()) is False

    def test_carries_the_readonly_flag(self, mocker, tmp_path, key):
        (tmp_path / "viewer").write_text(key.export_public_key().decode())
        config = build_config(
            mocker,
            users={"viewer": mocker.Mock(readonly=True)},
            authorized_keys_dir=str(tmp_path),
        )
        server, conn = build_server(mocker, config)

        assert server.validate_public_key("viewer", key.convert_to_public()) is True
        assert remembered_user(conn).readonly is True


class TestHandshakeGrace:
    async def test_a_connection_that_never_reaches_auth_is_closed(
        self, mocker, monkeypatch
    ):
        from vulquantafs.app.sftp import server as server_module

        monkeypatch.setattr(server_module, "SESSION_GRACE_SECONDS", 0.05)
        server, conn = build_server(mocker, build_config(mocker, users={}))

        await asyncio.sleep(0.2)

        conn.close.assert_called_once_with()

    async def test_a_connection_that_reaches_auth_is_kept(self, mocker, monkeypatch):
        from vulquantafs.app.sftp import server as server_module

        monkeypatch.setattr(server_module, "SESSION_GRACE_SECONDS", 0.05)
        server, conn = build_server(mocker, build_config(mocker, users={}))
        server.begin_auth("whoever")

        await asyncio.sleep(0.2)

        conn.close.assert_not_called()

    async def test_a_departed_connection_is_not_reaped(self, mocker, monkeypatch):
        from vulquantafs.app.sftp import server as server_module

        monkeypatch.setattr(server_module, "SESSION_GRACE_SECONDS", 0.05)
        server, conn = build_server(mocker, build_config(mocker, users={}))
        server.connection_lost(None)

        await asyncio.sleep(0.2)

        conn.close.assert_not_called()
