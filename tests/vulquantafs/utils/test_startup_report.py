"""The start-up report and the redaction behind it."""

from unittest.mock import Mock

import pytest
import requests

from vulquantafs.config import NetworkConfig, ProxyConfig
from vulquantafs.utils import startup_report
from vulquantafs.utils.redact import REDACTED, redact_secrets, redact_text


def test_every_credential_is_masked():
    config = {
        "backends": {
            "telegram": {
                "api_id": 1,
                "api_hash": "S1",
                "bot": {"token": "S2", "tokens": ["S3", "S4"]},
                "account": {"session_string": "S5"},
            },
            "discord": {"bot_token": "S6", "bot_tokens": ["S7"]},
        },
        "network": {"backends": {"discord": "socks5h://me:S8@10.0.0.1:1080"}},
        "vulquantafs": {
            "users": {"me": {"password": "S9", "readonly": True}},
            "jwt": {"secret": "S10", "life": 3600},
            "encryption": {"passphrase": "S11", "passphrase_env": "VAR"},
        },
        "metadata": {"github_repo": {"access_token": "S12"}},
    }

    masked = redact_secrets(config)
    text = repr(masked)

    for i in range(1, 13):
        assert f"'S{i}'" not in text and f":S{i}@" not in text
    assert masked["backends"]["telegram"]["api_id"] == 1
    assert masked["vulquantafs"]["encryption"]["passphrase_env"] == "VAR"
    assert masked["vulquantafs"]["users"]["me"]["readonly"] is True
    assert (
        masked["network"]["backends"]["discord"]
        == f"socks5h://me:{REDACTED}@10.0.0.1:1080"
    )


@pytest.mark.parametrize(
    "text, expected",
    [
        ("http://u:p@h:1", f"http://u:{REDACTED}@h:1"),
        ("http://u:p@ss@h:1/x", f"http://u:{REDACTED}@h:1/x"),
        ("https://tok123@github.com/a", f"https://{REDACTED}@github.com/a"),
        ("http://h:1/a@b", "http://h:1/a@b"),
    ],
)
def test_url_userinfo(text, expected):
    assert redact_text(text) == expected


class FakeSession:
    def __init__(self, text=None, error=None):
        self.text, self.error = text, error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, timeout):
        assert url == "https://ifconfig.me/ip" and timeout
        if self.error:
            raise self.error
        return Mock(text=self.text)


PROXY = ProxyConfig.from_url("socks5h://u:hunter2@10.0.0.1:1080")


@pytest.mark.parametrize(
    "session, expected",
    [
        (FakeSession("203.0.113.7\n"), "203.0.113.7"),
        (FakeSession("2001:db8::1"), "2001:db8::1"),
        (FakeSession("<html>blocked</html>"), "unavailable (unexpected answer)"),
    ],
)
def test_public_ip_asks_through_the_proxy(mocker, session, expected):
    factory = mocker.patch.object(
        startup_report, "requests_session", return_value=session
    )

    assert startup_report.public_ip(PROXY) == expected
    factory.assert_called_once_with(PROXY)


def test_a_failed_ip_lookup_does_not_leak_the_password(mocker):
    error = requests.ConnectionError("cannot reach socks5h://u:hunter2@10.0.0.1:1080")
    mocker.patch.object(
        startup_report, "requests_session", return_value=FakeSession(error=error)
    )

    line = startup_report.public_ip(PROXY)

    assert line.startswith("unavailable") and "hunter2" not in line


def config_with(**backends):
    config = Mock()
    config.network = NetworkConfig.from_dict({"backends": backends})
    config.uses_backend = {"telegram": True, "discord": True}
    config.vulquantafs.metadata = None
    return config


def test_routes_show_each_platform_and_ask_each_proxy_once(mocker):
    mocker.patch.object(
        startup_report,
        "network_targets",
        return_value={"telegram": [], "discord": [], "github": []},
    )
    lookup = mocker.patch.object(startup_report, "public_ip", return_value="1.2.3.4")
    proxy = "socks5h://u:hunter2@10.0.0.1:1080"

    lines = startup_report.route_lines(config_with(telegram=proxy, discord=proxy))

    lookup.assert_called_once()
    assert lines[1].startswith("  telegram: via ") and "1.2.3.4" in lines[1]
    assert lines[3] == "  github: direct (no proxy)"
    assert "hunter2" not in "".join(lines)


def test_a_direct_deployment_contacts_no_third_party(mocker):
    mocker.patch.object(
        startup_report, "network_targets", return_value={"telegram": []}
    )
    factory = mocker.patch.object(startup_report, "requests_session")

    startup_report.route_lines(config_with())

    factory.assert_not_called()


def test_the_report_logs_logo_specs_commit_and_redacted_config(
    mocker, tmp_path, monkeypatch, caplog
):
    path = tmp_path / "config.yaml"
    path.write_text("backends:\n  discord:\n    bot_token: hunter2\n")
    mocker.patch.object(startup_report, "get_config_file_path", return_value=str(path))
    mocker.patch.object(startup_report, "network_targets", return_value={})
    monkeypatch.setenv("VULQUANTAFS_COMMIT", "0123456789abcdef")

    with caplog.at_level("INFO"):
        startup_report.log_startup_report(config_with())

    for expected in ("███", "cpu: ", "commit: 0123456789ab", "outbound routes:"):
        assert expected in caplog.text
    assert "bot_token: <redacted>" in caplog.text
    assert "hunter2" not in caplog.text
    assert startup_report.version() != "unknown"


def test_the_report_never_stops_the_start_up(mocker, caplog):
    mocker.patch.object(
        startup_report, "system_specs", side_effect=ValueError("hunter2")
    )

    startup_report.log_startup_report(config_with())

    assert "Could not complete the startup report" in caplog.text
    assert "hunter2" not in caplog.text
