"""The startup banner: redaction of the config and the printed panel."""

import io
from contextlib import redirect_stdout
from typing import Any, Dict

import yaml

from vulquantafs.config import Config
from vulquantafs.utils import banner
from vulquantafs.utils.banner import (
    collect_system_info,
    get_commit,
    print_startup_banner,
    redact_config_data,
)


def test_secret_keys_are_redacted_recursively():
    data = {
        "api_hash": "secret-hash",
        "bot_tokens": ["t1", "t2"],
        "password": "",
        "nested": {"jwt": {"secret": "s", "life": 604800}},
        "host": "0.0.0.0",
        "list": [{"access_token": "tok"}, {"port": 1}],
    }
    redacted = redact_config_data(data)

    assert redacted["api_hash"] == banner.REDACTED
    assert redacted["bot_tokens"] == [banner.REDACTED, banner.REDACTED]
    assert redacted["password"] == ""
    assert redacted["nested"]["jwt"]["secret"] == banner.REDACTED
    assert redacted["nested"]["jwt"]["life"] == 604800
    assert redacted["host"] == "0.0.0.0"
    assert redacted["list"][0]["access_token"] == banner.REDACTED
    assert redacted["list"][1]["port"] == 1

    # The original data is untouched.
    assert data["api_hash"] == "secret-hash"


def test_a_proxy_block_is_redacted_by_its_password_key():
    data = {"entries": {"main": {"host": "h", "password": "p", "port": 1}}}
    redacted = redact_config_data(data)
    assert redacted["entries"]["main"]["password"] == banner.REDACTED
    assert redacted["entries"]["main"]["host"] == "h"


def test_the_commit_prefers_the_environment(monkeypatch):
    monkeypatch.setenv("VULQUANTAFS_COMMIT", "abc1234")
    assert get_commit() == "abc1234"


CONFIG: Dict[str, Any] = {
    "backends": {
        "telegram": {
            "api_id": 12345,
            "api_hash": "hash123",
            "bot": {"token": "bot_token", "session_file": "bot.session"},
        }
    },
    "stores": {"tg-main": {"backend": "telegram", "channel": "-1001"}},
    "filesystems": {"media": {"primary": "tg-main"}},
    "vulquantafs": {
        "users": {"user": {"password": "pw"}},
        "jwt": {"secret": "jwt_secret", "algorithm": "HS256", "life": 3600},
        "server": {"host": "0.0.0.0", "port": 8080},
    },
}


def write_config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(CONFIG))
    return str(path)


def test_the_banner_prints_system_info_and_a_redacted_config(tmp_path):
    config = Config.from_dict(CONFIG)
    path = write_config(tmp_path)

    out = io.StringIO()
    with redirect_stdout(out):
        print_startup_banner(config, path)
    text = out.getvalue()

    for key in ("OS", "Kernel", "CPU", "Memory", "Python", "VulquantaFS"):
        assert f"{key:<14}:" in text
    assert "Configuration (secrets redacted)" in text
    assert "bot_token" not in text
    assert "hash123" not in text
    assert "jwt_secret" not in text
    assert banner.REDACTED in text
    # Non-secret values survive so the report still reads as a config.
    assert "0.0.0.0" in text


def test_the_banner_reports_a_configured_memory_cap_and_proxies(tmp_path):
    config = Config.from_dict(
        {
            **CONFIG,
            "vulquantafs": {
                **CONFIG["vulquantafs"],
                "memory": {"max_ram_mb": 512},
            },
            "proxies": {
                "kill_switch": True,
                "entries": {"main": {"scheme": "socks5", "host": "h", "port": 1}},
                "services": {"telegram": "main"},
            },
        }
    )
    path = write_config(tmp_path)

    out = io.StringIO()
    with redirect_stdout(out):
        print_startup_banner(config, path)
    text = out.getvalue()

    assert "Memory cap" in text
    assert "512 MiB" in text
    assert "Proxy (telegram)" in text
    assert "kill switch ON" in text


def test_a_missing_config_file_only_skips_the_config_section(tmp_path):
    config = Config.from_dict(CONFIG)
    out = io.StringIO()
    with redirect_stdout(out):
        print_startup_banner(config, str(tmp_path / "missing.yaml"))
    assert "Configuration (secrets redacted)" not in out.getvalue()
    assert "VulquantaFS" in out.getvalue()


def test_the_system_info_rows_are_complete():
    rows = dict(collect_system_info())
    for key in ("OS", "Kernel", "Arch", "CPU", "Memory", "Disk", "Python"):
        assert key in rows
        assert rows[key]
