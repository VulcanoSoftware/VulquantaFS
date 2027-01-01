import io

import pytest
import yaml

from vulquantafs import redact, startup
from vulquantafs.config import Config

SECRETS = [
    "123456:BOT-TOKEN-SECRET",
    "api-hash-secret-value",
    "user-password-xyz",
    "jwt-secret-value-abc",
    "gh-access-token-123",
    "proxy-pass-777",
    "proxy-user-555",
    "passphrase-secret-42",
    "discord-bot-token-999",
]


def config_dict():
    return {
        "backends": {
            "telegram": {
                "api_id": 1,
                "api_hash": "api-hash-secret-value",
                "bot": {"token": "123456:BOT-TOKEN-SECRET", "session_file": "s"},
            },
            "discord": {"bot_tokens": ["discord-bot-token-999"]},
        },
        "stores": {
            "tg": {"backend": "telegram", "channel": "-1001"},
            "dc": {"backend": "discord", "channel": "5"},
        },
        "filesystems": {
            "main": {
                "primary": "tg",
                "mirrors": ["dc"],
                "metadata": {
                    "type": "github_repo",
                    "github_repo": {
                        "repo": "o/r",
                        "commit": "main",
                        "access_token": "gh-access-token-123",
                    },
                },
            }
        },
        "network": {
            "proxies": {
                "telegram": {
                    "url": "socks5h://proxy-user-555:proxy-pass-777@10.0.0.1:1080",
                    "kill_switch": True,
                }
            }
        },
        "vulquantafs": {
            "users": {"alice": {"password": "user-password-xyz", "admin": True}},
            "jwt": {"secret": "jwt-secret-value-abc", "algorithm": "HS256", "life": 60},
            "server": {"host": "0.0.0.0", "port": 1900},
            "encryption": {
                "enabled": True,
                "passphrase": "passphrase-secret-42",
                "master_salt_file": "salt",
            },
            "memory": {"max_mb": 512},
        },
    }


@pytest.fixture
def config():
    return Config.from_dict(config_dict())


class TestRedaction:
    def test_no_secret_value_appears_anywhere_in_the_report(self, config):
        report = startup.render(config)
        for secret in SECRETS:
            assert secret not in report, secret

    def test_non_secrets_stay_visible(self, config):
        report = startup.render(config)
        for visible in (
            "alice",
            "1900",
            "o/r",
            "512 MiB soft budget",
            "10.0.0.1:1080",
            "kill switch on",
        ):
            assert visible in report

    def test_proxy_overview_shows_host_but_never_credentials(self, config):
        line = [
            l
            for l in startup.proxy_overview(config.network)
            if l.startswith("telegram")
        ][0]
        assert (
            line == "telegram: socks5h://10.0.0.1:1080, authenticated (kill switch on)"
        )

    def test_redaction_is_by_key_so_new_fields_are_covered(self):
        data = {
            "new_service": {
                "api_token": "tok-abcdef",
                "client_secret": "sec-abcdef",
                "name": "ok",
            }
        }
        out, found = redact.redact_config(data)
        assert out["new_service"] == {
            "api_token": "***",
            "client_secret": "***",
            "name": "ok",
        }
        assert set(found) == {"tok-abcdef", "sec-abcdef"}

    def test_secrets_are_scrubbed_from_free_text_and_urls(self):
        text = redact.mask_text(
            "failed: socks5://u:pw@h:1 and tok-abcdef", ["tok-abcdef"]
        )
        assert "pw" not in text and "tok-abcdef" not in text

    def test_paths_that_mention_keys_are_not_hidden(self):
        assert not redact.is_sensitive_key("host_key_file")
        assert not redact.is_sensitive_key("master_salt_file")
        assert (
            redact.is_sensitive_key("bot_tokens")
            and redact.is_sensitive_key("passphrase_env") is True
        )

    def test_the_effective_config_section_is_valid_yaml(self, config):
        report = startup.render(config)
        body = report.split("[Effective configuration] (secrets redacted)\n", 1)[1]
        parsed = yaml.safe_load(body)
        assert parsed["vulquantafs"]["jwt"]["secret"] == "***"


class TestContent:
    def test_all_sections_and_fields_are_present(self, config):
        report = startup.render(config)
        for needle in (
            "[System]",
            "[Software]",
            "[Application]",
            "OS",
            "Kernel",
            "CPU",
            "RAM total",
            "RAM available",
            "Architecture",
            "Python",
            "VulquantaFS",
            "Commit",
            "Build",
            "Dependencies",
            "Backends",
            "telegram, discord",
            "Proxies",
            "RAM limit",
            "1 administrator(s)",
            "SFTP" if False else "WebDAV :1900",
        ):
            assert needle in report, needle

    def test_commit_comes_from_the_build_environment(self, config, monkeypatch):
        monkeypatch.setenv("VULQUANTAFS_COMMIT", "abcdef1234567890")
        monkeypatch.setenv("VULQUANTAFS_BUILD", "2026-12-17")
        report = startup.render(config)
        assert "abcdef123456" in report and "2026-12-17" in report

    def test_plain_text_without_a_terminal(self, config):
        out = io.StringIO()
        startup.print_banner(config, out)
        assert "\033[" not in out.getvalue()

    def test_missing_system_information_is_shown_as_unknown(self, config, monkeypatch):
        monkeypatch.setattr(startup, "_read", lambda p: None)
        monkeypatch.setattr(
            startup.subprocess,
            "run",
            lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()),
        )
        monkeypatch.delenv("VULQUANTAFS_COMMIT", raising=False)
        report = startup.render(config)
        assert "RAM total      unknown" in report
        assert "Commit         unknown" in report

    def test_default_config_without_new_blocks(self):
        d = config_dict()
        del d["network"]
        d["vulquantafs"].pop("memory")
        report = startup.render(Config.from_dict(d))
        assert "none (bounded buffers only)" in report and "telegram: direct" in report


def test_url_password_containing_an_at_sign_is_fully_masked():
    from vulquantafs.redact import mask_text

    assert (
        mask_text("https://user:pa@ss@gitlab.example/x")
        == "https://***@gitlab.example/x"
    )
    assert mask_text("https://u:p@h/a@b") == "https://***@h/a@b"
    assert mask_text("http://h/plain") == "http://h/plain"


def test_the_internet_gets_a_section_of_its_own(config):
    report = startup.render(
        config, internet=[("Download", "94.3 Mbps"), ("Upload limit", "none")]
    )
    assert "[Internet]" in report
    assert "  Download" in report and "94.3 Mbps" in report
    assert report.index("[Internet]") < report.index("[Effective configuration]")
    assert "[Internet]" not in startup.render(config)


def test_the_configured_limits_are_read():
    data = config_dict()
    data["vulquantafs"]["bandwidth"] = {"upload_limit": "80%", "download_limit": 50}
    limits = Config.from_dict(data).vulquantafs.bandwidth
    assert limits.upload_limit is not None and limits.upload_limit.percent == 80
    assert limits.download_limit is not None and limits.download_limit.mbps == 50
