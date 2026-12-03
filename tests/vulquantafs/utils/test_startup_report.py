"""The startup report: specs, outbound routes and the redacted config."""

import logging

import pytest
import yaml

from tests.vulquantafs.config.test_stores import current_layout
from vulquantafs.config import Config
from vulquantafs.utils import startup_report
from vulquantafs.utils.startup_report import (
    log_startup_report,
    outbound_routes,
    redact_secrets,
    system_specs,
    used_network_platforms,
)


class TestRedactSecrets:
    def test_secret_keys_are_masked(self):
        data = {
            "api_hash": "hash123",
            "bot_tokens": ["token1", ""],
            "jwt": {"secret": "jwt_secret"},
            "users": {"user": {"password": "pw"}},
        }

        out = redact_secrets(data)

        assert out["api_hash"] == "<redacted>"
        assert out["bot_tokens"] == ["<redacted>", ""]
        assert out["jwt"]["secret"] == "<redacted>"
        assert out["users"]["user"]["password"] == "<redacted>"

    def test_a_passphrase_env_stays_readable(self):
        data = {
            "encryption": {
                "passphrase": "secret",
                "passphrase_env": "VULQUANTAFS_MASTER_PASSPHRASE",
            }
        }

        out = redact_secrets(data)

        assert out["encryption"]["passphrase"] == "<redacted>"
        assert out["encryption"]["passphrase_env"] == "VULQUANTAFS_MASTER_PASSPHRASE"

    def test_a_proxy_url_keeps_its_address_but_loses_its_password(self):
        data = {"backends": {"telegram": "socks5://user:pw@127.0.0.1:1080"}}

        out = redact_secrets(data)

        assert out["backends"]["telegram"] == "socks5://user:<redacted>@127.0.0.1:1080"

    def test_a_proxy_url_without_a_password_passes_through(self):
        data = {"backends": {"telegram": "socks5h://proxy.example:1080"}}

        assert redact_secrets(data) == data


class TestOutboundRoutes:
    def test_a_proxied_platform_names_its_proxy(self):
        data = current_layout()
        data["network"] = {"backends": {"telegram": "socks5h://127.0.0.1:40000"}}
        config = Config.from_dict(data)

        assert outbound_routes(config) == ["telegram: via socks5h://127.0.0.1:40000"]

    def test_a_platform_without_a_proxy_connects_directly(self):
        config = Config.from_dict(current_layout())

        assert outbound_routes(config) == ["telegram: direct connection (no proxy)"]

    def test_unused_platforms_are_left_out(self):
        config = Config.from_dict(current_layout())

        assert "discord" not in used_network_platforms(config)
        assert "github" not in used_network_platforms(config)


class TestSystemSpecs:
    def test_the_specs_cover_host_os_and_python(self):
        lines = system_specs()

        assert any(line.startswith("host: ") for line in lines)
        assert any(line.startswith("os: ") for line in lines)
        assert any(line.startswith("python: ") for line in lines)


class TestLogStartupReport:
    def test_the_report_shows_specs_routes_and_the_redacted_config(
        self, tmp_path, monkeypatch, caplog
    ):
        data = current_layout()
        data["backends"]["telegram"]["api_hash"] = "hash123"
        data["network"] = {
            "backends": {"telegram": "socks5h://user:pw@127.0.0.1:40000"}
        }
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(data))
        monkeypatch.setattr(startup_report, "get_config_file_path", lambda: str(path))
        config = Config.from_dict(data)

        with caplog.at_level(logging.INFO, logger=startup_report.__name__):
            log_startup_report(config)

        text = "\n".join(record.getMessage() for record in caplog.records)
        assert "python: " in text
        assert "telegram: via socks5h://user:***@127.0.0.1:40000" in text
        assert "api_hash" in text
        assert "hash123" not in text
        assert "pw@127.0.0.1" not in text
