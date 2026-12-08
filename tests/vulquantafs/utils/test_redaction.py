import logging

import pytest

from vulquantafs.utils import redaction
from vulquantafs.utils.redaction import (
    REDACTED,
    ScrubbingFormatter,
    SecretFilter,
    forget_secrets,
    register_config_secrets,
    register_secret,
    scrub,
)

BOT_TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"


@pytest.fixture(autouse=True)
def clean_registry():
    forget_secrets()
    yield
    forget_secrets()


class TestScrub:
    def test_a_password_in_a_proxy_url_is_masked(self):
        assert (
            scrub("socks5://alice:hunter2@proxy.example:1080")
            == "socks5://alice:***@proxy.example:1080"
        )

    def test_the_user_of_a_proxy_url_stays_readable(self):
        assert "alice" in scrub("socks5h://alice:hunter2@proxy.example:1080")

    def test_a_url_without_credentials_is_untouched(self):
        assert (
            scrub("socks5://proxy.example:1080 is unreachable")
            == "socks5://proxy.example:1080 is unreachable"
        )

    def test_a_bot_token_is_masked(self):
        assert scrub(f"login failed for {BOT_TOKEN}") == f"login failed for {REDACTED}"

    def test_a_bot_token_inside_a_url_is_masked(self):
        assert BOT_TOKEN not in scrub(f"https://api.telegram.org/bot{BOT_TOKEN}/getMe")

    def test_a_registered_secret_is_masked_wherever_it_appears(self):
        register_secret("SuperSecretPassword123")

        assert (
            scrub("password changed to SuperSecretPassword123 for admin")
            == f"password changed to {REDACTED} for admin"
        )

    def test_a_short_value_is_not_registered(self):
        register_secret("abc")

        assert scrub("abc is not a secret") == "abc is not a secret"

    def test_a_secret_that_contains_another_is_masked_whole(self):
        register_secret("abcdef")
        register_secret("abcdefghij")

        assert scrub("abcdefghij") == REDACTED

    def test_a_non_string_is_ignored(self):
        register_secret(None)  # type: ignore[arg-type]
        register_secret(12345)  # type: ignore[arg-type]

        assert scrub("nothing to mask") == "nothing to mask"

    def test_empty_text_is_returned_as_is(self):
        assert scrub("") == ""


class TestSecretFilter:
    def build(self, message, *args):
        return logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg=message,
            args=args,
            exc_info=None,
        )

    def test_the_message_is_rewritten(self):
        record = self.build("proxy %s failed", "socks5://bob:secret@proxy.example:1080")

        assert SecretFilter().filter(record) is True

        assert record.getMessage() == "proxy socks5://bob:***@proxy.example:1080 failed"
        assert record.args == ()

    def test_a_registered_secret_is_removed_from_arguments(self):
        register_secret("SuperSecretPassword123")
        record = self.build("login as admin with %s", "SuperSecretPassword123")

        SecretFilter().filter(record)

        assert record.getMessage() == f"login as admin with {REDACTED}"

    def test_a_clean_message_keeps_its_arguments(self):
        record = self.build("uploaded %s", "file.bin")

        SecretFilter().filter(record)

        assert record.args == ("file.bin",)

    def test_a_broken_format_string_passes_through(self):
        record = self.build("uploaded %s and %s", "one")

        assert SecretFilter().filter(record) is True


class TestScrubbingFormatter:
    def test_the_traceback_is_scrubbed(self):
        formatter = ScrubbingFormatter("%(message)s")
        try:
            raise RuntimeError("cannot reach socks5://carol:hunter2@proxy.example:1080")
        except RuntimeError:
            import sys

            record = logging.LogRecord(
                name="test",
                level=logging.ERROR,
                pathname=__file__,
                lineno=1,
                msg="proxy failed",
                args=(),
                exc_info=sys.exc_info(),
            )

        formatted = formatter.format(record)

        assert "hunter2" not in formatted
        assert "socks5://carol:***@proxy.example:1080" in formatted


class TestConfigSecrets:
    def test_the_credentials_of_a_loaded_config_are_registered(self, mocker):
        user = mocker.Mock(password="UserPassword123")
        config = mocker.Mock()
        config.telegram.api_hash = "0123456789abcdef0123456789abcdef"
        config.telegram.bot.token = BOT_TOKEN
        config.discord.bot_tokens = ["discord-token-value"]
        config.vulquantafs.jwt.secret = "jwt-secret-value"
        config.vulquantafs.encryption.passphrase = "encryption-passphrase"
        config.vulquantafs.encryption.passphrase_env = None
        config.vulquantafs.encryption.passphrase_file = None
        config.vulquantafs.users = {"admin": user}
        config.filesystems = {}
        config.network.configured = {}

        register_config_secrets(config)

        for secret in (
            "UserPassword123",
            "0123456789abcdef0123456789abcdef",
            BOT_TOKEN,
            "discord-token-value",
            "jwt-secret-value",
            "encryption-passphrase",
        ):
            assert scrub(f"value: {secret}") == f"value: {REDACTED}"

    def test_a_metadata_token_is_registered(self, mocker):
        entry = mocker.Mock()
        entry.github_repo.access_token = "ghp_metadata_token_value"
        entry.gitlab_repo = None
        filesystem = mocker.Mock(metadata=entry, metadata_mirrors=[])
        config = mocker.Mock(
            telegram=None,
            discord=None,
            vulquantafs=mocker.Mock(
                jwt=None,
                encryption=None,
                users={},
            ),
            filesystems={"default": filesystem},
            network=None,
        )

        register_config_secrets(config)

        assert scrub("token ghp_metadata_token_value") == f"token {REDACTED}"

    def test_the_passphrase_is_read_from_its_env_variable(self, mocker, monkeypatch):
        monkeypatch.setenv("VQFS_PASSPHRASE", "from-the-environment")
        config = mocker.Mock(
            telegram=None,
            discord=None,
            vulquantafs=mocker.Mock(
                jwt=None,
                encryption=mocker.Mock(
                    passphrase=None,
                    passphrase_env="VQFS_PASSPHRASE",
                    passphrase_file=None,
                ),
                users={},
            ),
            filesystems={},
            network=None,
        )

        register_config_secrets(config)

        assert scrub("passphrase from-the-environment") == f"passphrase {REDACTED}"

    def test_a_missing_passphrase_file_is_ignored(self, mocker, tmp_path):
        config = mocker.Mock(
            telegram=None,
            discord=None,
            vulquantafs=mocker.Mock(
                jwt=None,
                encryption=mocker.Mock(
                    passphrase=None,
                    passphrase_env=None,
                    passphrase_file=str(tmp_path / "gone"),
                ),
                users={},
            ),
            filesystems={},
            network=None,
        )

        register_config_secrets(config)

        assert scrub("nothing") == "nothing"


class TestStartupReport:
    def test_a_failing_proxy_does_not_leak_its_password(self, mocker):
        import requests

        from vulquantafs.utils import startup_report

        proxy = mocker.Mock()
        session = mocker.Mock()
        session.get.side_effect = requests.RequestException(
            "Cannot connect to socks5://dave:hunter2@proxy.example:1080"
        )
        mocker.patch.object(startup_report, "requests_session", return_value=session)

        result = startup_report.proxy_public_ip(proxy)

        assert "hunter2" not in result
        assert "dave:***@" in result
        session.close.assert_called_once()

    def test_the_report_uses_the_scrubber(self):
        assert redaction.scrub is scrub
