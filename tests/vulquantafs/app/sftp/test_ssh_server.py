import logging

import pytest

from vulquantafs.app.sftp.server import (
    MAX_SESSIONS,
    USER_INFO_KEY,
    RefusingSSHServer,
    SessionGate,
    TGFSSSHServer,
    make_server_factory,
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


def build_gate(server):
    """The gate a factory shares with every server it builds."""
    assert isinstance(server, TGFSSSHServer)
    assert server._gate is not None
    return server._gate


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


class TestSessionGate:
    """The cap that keeps a connection-per-file client from taking the host down."""

    def test_the_default_cap_is_generous_but_finite(self):
        from vulquantafs.app.sftp.server import MAX_SESSIONS

        assert MAX_SESSIONS == 32
        assert SessionGate()._limit == MAX_SESSIONS

    def test_a_session_takes_a_slot_and_gives_it_back(self):
        gate = SessionGate(limit=2)

        gate.enter()
        gate.enter()
        assert gate.active == 2

        gate.leave()
        assert gate.active == 1

    def test_a_session_beyond_the_cap_is_refused(self):
        gate = SessionGate(limit=1)
        gate.enter()

        with pytest.raises(ConnectionRefusedError, match="At most 1 SFTP session"):
            gate.enter()

        # The refusal costs nothing: the count did not move.
        assert gate.active == 1

    def test_a_refusal_tells_the_client_what_to_do(self):
        gate = SessionGate(limit=0)

        with pytest.raises(
            ConnectionRefusedError, match="retry when the others finish"
        ):
            gate.enter()

    def test_a_freed_slot_is_usable_again(self):
        gate = SessionGate(limit=1)
        gate.enter()
        gate.leave()

        gate.enter()

        assert gate.active == 1

    def test_leaving_more_often_than_entering_does_not_go_negative(self):
        gate = SessionGate(limit=1)
        gate.enter()
        gate.leave()
        gate.leave()

        assert gate.active == 0

    def test_a_session_without_a_gate_is_harmless(self, mocker):
        server = TGFSSSHServer(build_config(mocker))

        server.connection_lost(None)

        assert server._gate_released is False

    def test_a_lost_connection_frees_its_slot_once(self, mocker):
        gate = SessionGate(limit=1)
        server = TGFSSSHServer(build_config(mocker), gate)
        gate.enter()
        server.connection_made(mocker.Mock())

        server.connection_lost(None)
        server.connection_lost(None)

        assert gate.active == 0
        assert server._gate_released is True

    def test_a_lost_connection_is_logged_at_debug(self, mocker, caplog):
        server = TGFSSSHServer(build_config(mocker))

        with caplog.at_level(logging.DEBUG):
            server.connection_lost(ConnectionResetError("gone"))

        assert "SFTP connection lost: gone" in caplog.text

    def test_the_factory_counts_before_the_handshake(self, mocker):
        factory = make_server_factory(build_config(mocker))

        server = factory()

        assert isinstance(server, TGFSSSHServer)
        assert server._gate is not None
        assert server._gate.active == 1

    def test_the_factory_shares_one_gate_between_sessions(self, mocker):
        factory = make_server_factory(build_config(mocker))

        first, second = factory(), factory()

        assert isinstance(first, TGFSSSHServer)
        assert isinstance(second, TGFSSSHServer)
        assert first._gate is second._gate
        assert first._gate is not None
        assert first._gate.active == 2

    def test_the_factory_refuses_beyond_the_cap(self, mocker):
        factory = make_server_factory(build_config(mocker))
        gate = build_gate(factory())
        for _ in range(MAX_SESSIONS - 1):
            factory()

        server = factory()

        assert isinstance(server, RefusingSSHServer)
        # A refusal costs no slot: the cap still counts live sessions only.
        assert gate.active == MAX_SESSIONS


class TestRefusingServer:
    """A refusal has to close the connection, not raise into asyncssh.

    ``asyncssh`` builds the server object inside ``connection_made``, so an
    exception there is reported as an unhandled callback error and the
    transport is left open. That is what a stall left behind: thirty-six
    half-open connections that the clients waited out.
    """

    def test_connection_made_disconnects_with_a_reason(self, mocker):
        server = RefusingSSHServer("At most 32 SFTP sessions may run at once")
        conn = mocker.Mock()

        server.connection_made(conn)

        conn.disconnect.assert_called_once()
        code, reason = conn.disconnect.call_args.args
        assert code == 12  # SSH_DISCONNECT_TOO_MANY_CONNECTIONS
        assert "At most 32 SFTP sessions" in reason

    def test_a_refusal_is_logged_at_warning(self, mocker, caplog):
        server = RefusingSSHServer("at the cap")

        with caplog.at_level(logging.WARNING):
            server.connection_made(mocker.Mock())

        assert "Refused SFTP connection: at the cap" in caplog.text

    def test_a_refusal_offers_no_authentication(self):
        server = RefusingSSHServer("at the cap")

        assert server.begin_auth("admin") is False

    def test_a_refusal_keeps_no_reference_to_the_connection(self, mocker):
        server = RefusingSSHServer("at the cap")
        conn = mocker.Mock()
        server.connection_made(conn)

        server.connection_lost(None)

        assert server._conn is None

    def test_a_refusal_never_raises_out_of_the_factory(self, mocker):
        factory = make_server_factory(build_config(mocker))
        gate = build_gate(factory())
        for _ in range(MAX_SESSIONS - 1):
            factory()

        server = factory()

        # The factory must hand asyncssh a server, not an exception.
        assert isinstance(server, RefusingSSHServer)
        assert gate.active == MAX_SESSIONS


class TestSessionKeepalive:
    """A session whose client vanished must give its slot back.

    A frozen process misses the client's own timeout; the client then sends
    nothing more, no FIN arrives, and the session kept counting against
    ``MAX_SESSIONS`` forever. The FileZilla test ended with 32 such
    sessions, so every retry was refused by a server that looked full.
    """

    def test_connection_made_arms_the_keepalive(self, mocker):
        server = TGFSSSHServer(build_config(mocker))
        conn = mocker.Mock()

        server.connection_made(conn)

        conn.set_keepalive.assert_called_once()
        interval, count_max = conn.set_keepalive.call_args.args
        assert interval == 30.0
        assert count_max == 4

    def test_a_session_releases_its_slot_when_it_goes_away(self):
        import asyncio

        import asyncssh

        async def scenario():
            config = build_config_for_real_session()
            factory = make_server_factory(config)
            acceptor = await asyncssh.listen(
                host="127.0.0.1",
                port=0,
                server_factory=factory,
                server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
                encoding=None,
            )
            try:
                conn = await asyncssh.connect(
                    "127.0.0.1",
                    port=acceptor.get_port(),
                    known_hosts=None,
                    username="anonymous",
                )
                gate = build_gate(factory())  # a second session's view

                assert gate.active == 2
                conn.close()
                await conn.wait_closed()
                await asyncio.sleep(0.5)
                assert gate.active == 1
            finally:
                acceptor.close()
                await acceptor.wait_closed()

        asyncio.run(scenario())


def build_config_for_real_session():
    """A config object for a server that needs nothing but its user list."""
    import types

    return types.SimpleNamespace(
        vulquantafs=types.SimpleNamespace(users={}),
    )


def test_a_refused_session_is_closed_for_the_client():
    """End to end: FileZilla must see the refusal, not a silent socket."""
    import asyncio

    import asyncssh

    async def scenario():
        acceptor = await asyncssh.listen(
            host="127.0.0.1",
            port=0,
            server_factory=lambda: RefusingSSHServer(
                "At most 32 SFTP sessions may run at once; the server is at "
                "its cap, retry when the others finish"
            ),
            server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
            encoding=None,
        )
        try:
            with pytest.raises((asyncssh.Error, OSError)):
                await asyncio.wait_for(
                    asyncssh.connect(
                        "127.0.0.1",
                        port=acceptor.get_port(),
                        known_hosts=None,
                        username="admin",
                        password="secret",
                    ),
                    timeout=5,
                )
        finally:
            acceptor.close()
            await acceptor.wait_closed()

    asyncio.run(scenario())


class TestMemoryAdmission:
    """Near the memory ceiling a new session is turned away, not admitted.

    A client that opens one connection per file would otherwise keep
    feeding a process that is already out of room, and every transfer on
    the host dies together under the kernel's OOM killer.
    """

    @pytest.fixture
    def tight_memory(self, mocker):
        from vulquantafs.utils import memory

        previous = memory.guard()
        guard = memory.MemoryGuard(max_mb=100)
        mocker.patch.object(
            type(guard), "usage_bytes", new=property(lambda _: 95 * memory.MIB)
        )
        mocker.patch.object(
            type(guard), "limit_bytes", new=property(lambda _: 100 * memory.MIB)
        )
        memory.set_guard(guard)
        try:
            yield guard
        finally:
            memory.set_guard(previous)

    def test_a_session_is_refused_near_the_ceiling(self, mocker, tight_memory):
        factory = make_server_factory(build_config(mocker))

        server = factory()

        assert isinstance(server, RefusingSSHServer)
        assert "memory ceiling" in server._reason

    def test_a_refusal_costs_no_session_slot(self, mocker, tight_memory):
        factory = make_server_factory(build_config(mocker))

        factory()
        factory()

        # The gate was never entered, so nothing has to be released.
        with_room = factory()
        assert isinstance(with_room, RefusingSSHServer)

    def test_sessions_are_admitted_below_the_ceiling(self, mocker):
        from vulquantafs.utils import memory

        previous = memory.guard()
        guard = memory.MemoryGuard(max_mb=100)
        mocker.patch.object(
            type(guard), "usage_bytes", new=property(lambda _: 20 * memory.MIB)
        )
        mocker.patch.object(
            type(guard), "limit_bytes", new=property(lambda _: 100 * memory.MIB)
        )
        memory.set_guard(guard)
        try:
            assert isinstance(
                make_server_factory(build_config(mocker))(), TGFSSSHServer
            )
        finally:
            memory.set_guard(previous)
