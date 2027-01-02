"""Key exchange, passwords and keys through a real server and a real client."""

import logging
from types import SimpleNamespace
from typing import Any

import asyncssh
import pytest
from argon2 import PasswordHasher
from asyncssh.kex import get_kex_algs

from vulquantafs.app.sftp import start_sftp_server
from vulquantafs.app.sftp.kex import is_post_quantum, select_algorithms
from vulquantafs.auth import basic
from vulquantafs.config import SFTPConfig, UserConfig

MLKEM = "mlkem768x25519-sha256"
SNTRUP = "sntrup761x25519-sha512"
CLASSICAL = "curve25519-sha256"
PASSWORD = "the-right-one"
SUPPORTED = {name.decode() for name in get_kex_algs()}
needs_liboqs = pytest.mark.skipif(SNTRUP not in SUPPORTED, reason="needs liboqs")


@pytest.fixture
def start(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="vulquantafs")
    acceptors: list[asyncssh.SSHAcceptor] = []

    async def start(**sftp):
        users = {
            "alice": UserConfig(PasswordHasher(1, 64, 1).hash(PASSWORD), False),
            "old": UserConfig(PASSWORD, True),
        }
        app = SimpleNamespace(
            users=users,
            sftp=SFTPConfig.from_dict(
                {
                    "enabled": True,
                    "host": "127.0.0.1",
                    "host_key_file": str(tmp_path / "host_key"),
                    "rate_limit": {"initial_backoff_s": 0.01, "max_backoff_s": 0.02},
                    **sftp,
                }
            ),
        )
        app.sftp.port = 0
        config: Any = SimpleNamespace(vulquantafs=app)
        monkeypatch.setattr(basic, "config", config)
        acceptor = await start_sftp_server({}, config)
        assert acceptor is not None
        acceptors.append(acceptor)

        def connect(username="alice", **options):
            options = {"password": PASSWORD, "client_keys": None, **options}
            return asyncssh.connect(
                "127.0.0.1",
                acceptor.get_port(),
                username=username,
                known_hosts=None,
                config=None,
                agent_path=None,
                **options,
            )

        return connect

    yield start
    for acceptor in acceptors:
        acceptor.close()


class TestKeyExchange:
    @pytest.mark.parametrize(
        ("offered", "used"),
        [
            pytest.param([SNTRUP, CLASSICAL], SNTRUP, marks=needs_liboqs),
            pytest.param(
                [SNTRUP + "@openssh.com"],
                SNTRUP + "@openssh.com",
                marks=needs_liboqs,
            ),
            ([MLKEM, CLASSICAL], MLKEM),
            ([CLASSICAL], CLASSICAL),
            (["ecdh-sha2-nistp256"], "ecdh-sha2-nistp256"),
        ],
    )
    async def test_every_kind_of_client_gets_in_and_is_logged(
        self, start, caplog, offered, used
    ):
        connect = await start()
        async with connect(kex_algs=offered) as conn, conn.start_sftp_client() as sftp:
            assert await sftp.listdir("/") is not None

        kind = "post-quantum" if is_post_quantum(used) else "not post-quantum"
        lines = [m for m in caplog.messages if "key exchange" in m]
        assert lines == [
            f"SFTP connection from 127.0.0.1: key exchange {used} ({kind})"
        ]

    async def test_a_default_client_gets_post_quantum(self, start, caplog):
        connect = await start()
        async with connect():
            pass
        assert f"key exchange {MLKEM} (post-quantum)" in caplog.text

    async def test_new_keys_later_on_are_not_logged_again(self, start, caplog):
        connect = await start()
        async with (
            connect(rekey_bytes=2000) as conn,
            conn.start_sftp_client() as sftp,
        ):
            for _ in range(50):
                await sftp.listdir("/")
        assert caplog.text.count("key exchange") == 1

    async def test_without_fallback_a_classical_client_is_refused(self, start, caplog):
        connect = await start(classical_kex_fallback=False)
        with pytest.raises(asyncssh.KeyExchangeFailed):
            await connect(kex_algs=[CLASSICAL])
        # The server is fine, and its log says what was wrong.
        async with connect(kex_algs=[MLKEM]):
            pass
        assert "lost: 'No matching key exchange algorithm" in caplog.text

    async def test_a_chosen_list(self, start):
        connect = await start(kex_algorithms=[CLASSICAL])
        with pytest.raises(asyncssh.KeyExchangeFailed):
            await connect(kex_algs=[MLKEM])
        async with connect(kex_algs=[MLKEM, CLASSICAL]):
            pass


class TestSelectAlgorithms:
    def select(self, **sftp):
        return select_algorithms(SFTPConfig.from_dict(sftp))

    def test_post_quantum_comes_first(self):
        offered = self.select()
        assert offered[0] == MLKEM
        quantum = [is_post_quantum(name) for name in offered]
        assert quantum == sorted(quantum, reverse=True)
        assert CLASSICAL in offered

    @needs_liboqs
    def test_both_post_quantum_algorithms_are_there(self):
        assert self.select()[:3] == [MLKEM, SNTRUP, SNTRUP + "@openssh.com"]

    def test_without_fallback(self):
        assert all(map(is_post_quantum, self.select(classical_kex_fallback=False)))

    def test_an_unknown_algorithm_is_left_out_with_a_warning(self, caplog):
        assert self.select(kex_algorithms=["rot13", CLASSICAL]) == [CLASSICAL]
        assert "does not support the key exchange algorithm rot13" in caplog.text
        assert "no post-quantum" in caplog.text

    def test_without_liboqs_the_rest_works(self, mocker, caplog):
        left = [n for n in get_kex_algs() if not n.startswith(b"sntrup")]
        mocker.patch("vulquantafs.app.sftp.kex.get_kex_algs", return_value=left)
        offered = self.select()
        assert offered[0] == MLKEM and SNTRUP not in offered
        assert "needs the liboqs library" in caplog.text
        assert caplog.text.count("sntrup") == 1

    @pytest.mark.parametrize(
        "sftp",
        [
            {"kex_algorithms": ["rot13"]},
            {"kex_algorithms": [CLASSICAL], "classical_kex_fallback": False},
        ],
    )
    def test_nothing_left_is_an_error(self, sftp):
        with pytest.raises(ValueError, match="no usable key exchange"):
            self.select(**sftp)

    @pytest.mark.parametrize(
        "sftp",
        [
            {"kex_algorithms": MLKEM},
            {"kex_algorithms": [1]},
            {"classical_kex_fallback": "no"},
        ],
    )
    def test_refuses_nonsense_in_the_config(self, sftp):
        with pytest.raises(ValueError, match="sftp."):
            self.select(**sftp)


class TestPasswords:
    @pytest.mark.parametrize("username", ["alice", "old"])
    async def test_hashed_and_plain_passwords_work(self, start, username):
        connect = await start()
        async with connect(username):
            pass
        with pytest.raises(asyncssh.PermissionDenied):
            await connect(username, password="wrong")

    async def test_guessing_ends_in_a_lockout(self, start, caplog):
        connect = await start(
            rate_limit={
                "max_attempts_per_user": 3,
                "initial_backoff_s": 0.01,
                "max_backoff_s": 0.02,
            }
        )
        for i in range(3):
            with pytest.raises(asyncssh.PermissionDenied):
                await connect(password=f"guess-{i}")
        with pytest.raises(asyncssh.PermissionDenied):
            await connect()
        async with connect("old"):
            pass
        assert "3 wrong passwords for the username 'alice'" in caplog.text
        assert "guess-" not in caplog.text and PASSWORD not in caplog.text


class TestPublicKeys:
    @pytest.fixture
    def key(self):
        return asyncssh.generate_private_key("ssh-ed25519")

    @pytest.fixture
    async def connect(self, start, tmp_path, key):
        second = asyncssh.generate_private_key("ecdsa-sha2-nistp256")
        good = key.export_public_key().decode().strip()
        self.second = second
        (tmp_path / "keys").mkdir()
        (tmp_path / "keys" / "alice").write_text(
            "# my keys\n\n"
            "ssh-ed25519 AAAAbroken\n"
            'from="not an address/99",expiry-time="never" ' + good + "\n"
            "ssh-unknown AAAAC3NzaC1lZDI1NTE5 x\n"
            f"{good} laptop\n" + second.export_public_key().decode()
        )
        return await start(
            authorized_keys_dir=str(tmp_path / "keys"),
            rate_limit={
                "max_attempts_per_user": 2,
                "initial_backoff_s": 0.01,
                "max_backoff_s": 0.02,
            },
        )

    async def test_every_valid_key_works_despite_damaged_lines(
        self, connect, key, caplog
    ):
        for private in (key, self.second):
            async with connect(client_keys=[private], password=None):
                pass
        assert "Line 3 of" in caplog.text and "Line 5 of" in caplog.text
        assert "AAAA" not in caplog.text

    async def test_another_key_is_refused(self, connect):
        stranger = asyncssh.generate_private_key("ssh-ed25519")
        with pytest.raises(asyncssh.PermissionDenied):
            await connect(client_keys=[stranger], password=None)

    async def test_a_key_of_somebody_else_is_refused(self, connect, key):
        with pytest.raises(asyncssh.PermissionDenied):
            await connect("old", client_keys=[key], password=None)

    async def test_the_password_still_works_next_to_keys(self, connect):
        stranger = asyncssh.generate_private_key("ssh-ed25519")
        async with connect(client_keys=[stranger]):
            pass

    async def test_a_key_works_while_passwords_are_locked_out(self, connect, key):
        for _ in range(3):
            with pytest.raises(asyncssh.PermissionDenied):
                await connect(password="guess")
        async with connect(client_keys=[key], password=None):
            pass
