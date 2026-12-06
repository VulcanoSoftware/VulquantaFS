"""The startup report: machine facts, outbound routes and a redacted config."""

import logging
from unittest.mock import MagicMock

import pytest
import yaml

from tests.vulquantafs.config.test_stores import current_layout
from vulquantafs.config import Config
from vulquantafs.utils import startup_report
from vulquantafs.utils.startup_report import (
    LOGO,
    LOGO_WIDTH,
    _cgroup_memory_limit,
    _commit,
    _uptime,
    log_proxy_egress,
    log_startup_report,
    outbound_routes,
    proxy_public_ip,
    redact_secrets,
    render_startup_banner,
    system_specs,
    used_network_platforms,
)


class TestRedactSecrets:
    def test_secret_keys_are_masked(self) -> None:
        data = {
            "api_hash": "hash123",
            "bot_tokens": ["token1", ""],
            "jwt": {"secret": "jwt_secret"},
            "users": {"user": {"password": "pw"}},
        }

        out = redact_secrets(data)

        assert out["api_hash"] == "<redacted>"
        # An empty entry stays empty: there is nothing to hide.
        assert out["bot_tokens"] == ["<redacted>", ""]
        assert out["jwt"]["secret"] == "<redacted>"
        assert out["users"]["user"]["password"] == "<redacted>"

    def test_a_passphrase_env_stays_readable(self) -> None:
        data = {
            "encryption": {
                "passphrase": "secret",
                "passphrase_env": "VULQUANTAFS_MASTER_PASSPHRASE",
            }
        }

        out = redact_secrets(data)

        assert out["encryption"]["passphrase"] == "<redacted>"
        assert out["encryption"]["passphrase_env"] == "VULQUANTAFS_MASTER_PASSPHRASE"

    def test_a_proxy_url_keeps_its_address_but_loses_its_password(self) -> None:
        data = {
            "network": {
                "backends": {"telegram": {"url": "socks5://u:pw@proxy.example:1080"}}
            }
        }

        out = redact_secrets(data)

        assert (
            out["network"]["backends"]["telegram"]["url"]
            == "socks5://u:<redacted>@proxy.example:1080"
        )

    def test_a_proxy_url_without_a_password_passes_through(self) -> None:
        data = {
            "network": {
                "backends": {"telegram": {"url": "socks5h://proxy.example:1080"}}
            }
        }

        assert redact_secrets(data) == data

    def test_a_url_with_a_bare_user_is_not_touched(self) -> None:
        data = {"link": "http://user@proxy.example:8080"}

        assert redact_secrets(data) == data

    def test_lists_and_scalars_are_walked(self) -> None:
        data = {"servers": [{"password": "pw"}, "plain", 7]}

        out = redact_secrets(data)

        assert out["servers"] == [{"password": "<redacted>"}, "plain", 7]

    def test_an_empty_secret_is_left_empty(self) -> None:
        assert redact_secrets({"password": ""})["password"] == ""


class TestUsedNetworkPlatforms:
    def test_a_telegram_only_deployment_names_telegram(self) -> None:
        config = Config.from_dict(current_layout())

        assert used_network_platforms(config) == ["telegram"]

    def test_a_github_metadata_store_names_github(self) -> None:
        data = current_layout()
        data["filesystems"]["media"]["metadata"] = {
            "type": "github_repo",
            "github_repo": {
                "repo": "owner/repo",
                "commit": "master",
                "access_token": "token",
            },
        }
        config = Config.from_dict(data)

        assert "github" in used_network_platforms(config)

    def test_gitlab_metadata_names_gitlab(self) -> None:
        data = current_layout()
        data["filesystems"]["media"]["metadata"] = {
            "type": "gitlab_repo",
            "gitlab_repo": {
                "repo": "group/project",
                "branch": "main",
                "access_token": "token",
            },
        }
        config = Config.from_dict(data)

        assert "gitlab" in used_network_platforms(config)

    def test_a_platform_is_named_once_however_many_stores_use_it(self) -> None:
        data = current_layout()
        github = {
            "type": "github_repo",
            "github_repo": {
                "repo": "owner/repo",
                "commit": "master",
                "access_token": "token",
            },
        }
        other_repo = {
            "type": "github_repo",
            "github_repo": {
                "repo": "other/repo",
                "commit": "master",
                "access_token": "token",
            },
        }
        data["filesystems"]["media"]["metadata"] = github
        data["stores"]["tg-spare-2"] = {"backend": "telegram", "channel": "-1003"}
        data["filesystems"]["spare"] = {
            "primary": "tg-spare-2",
            "metadata": other_repo,
        }
        config = Config.from_dict(data)

        assert used_network_platforms(config).count("github") == 1


class TestOutboundRoutes:
    def test_a_proxied_platform_names_its_proxy(self) -> None:
        data = current_layout()
        data["network"] = {"backends": {"telegram": "socks5h://127.0.0.1:1080"}}
        config = Config.from_dict(data)

        assert outbound_routes(config) == ["telegram: via socks5h://127.0.0.1:1080"]

    def test_a_platform_without_a_proxy_connects_directly(self) -> None:
        config = Config.from_dict(current_layout())

        assert outbound_routes(config) == ["telegram: direct connection (no proxy)"]

    def test_a_password_is_masked_in_the_route(self) -> None:
        data = current_layout()
        data["network"] = {
            "backends": {"telegram": "socks5://alice:s3cret@proxy.example:1080"}
        }
        config = Config.from_dict(data)

        (line,) = outbound_routes(config)

        assert "s3cret" not in line
        assert line == "telegram: via socks5://alice:***@proxy.example:1080"

    def test_a_proxy_for_an_unused_platform_is_not_reported(self) -> None:
        data = current_layout()
        data["network"] = {"backends": {"discord": "socks5://proxy.example:1080"}}
        config = Config.from_dict(data)

        assert outbound_routes(config) == ["telegram: direct connection (no proxy)"]


class TestSystemSpecs:
    def test_the_specs_name_the_host_and_the_runtime(self) -> None:
        specs = system_specs()
        joined = "\n".join(specs)

        assert any(line.startswith("host: ") for line in specs)
        assert any(line.startswith("os: ") for line in specs)
        assert any(line.startswith("architecture: ") for line in specs)
        assert any(line.startswith("cpus: ") for line in specs)
        assert "python: " in joined
        assert "vulquantafs: " in joined
        assert "config: " in joined


class TestRenderStartupBanner:
    def test_the_logo_is_lined_up_next_to_the_specs(self) -> None:
        config = Config.from_dict(current_layout())

        rows = render_startup_banner(config)

        assert len(rows) >= len(LOGO)
        # The logo column has a fixed width, so every spec starts in the
        # same column and the panel reads as one table.
        for index, row in enumerate(rows[: len(LOGO)]):
            assert row[:LOGO_WIDTH] == LOGO[index].ljust(LOGO_WIDTH)

    def test_the_routes_are_part_of_the_banner(self) -> None:
        config = Config.from_dict(current_layout())

        rows = render_startup_banner(config)

        assert any("outbound routes:" in row for row in rows)
        assert any("telegram: direct connection (no proxy)" in row for row in rows)

    def test_no_route_is_stated_as_a_fact_of_the_machine(self) -> None:
        data = current_layout()
        data["network"] = {"backends": {"telegram": "socks5://proxy.example:1080"}}
        config = Config.from_dict(data)

        rows = render_startup_banner(config)

        assert any("telegram: via socks5://proxy.example:1080" in row for row in rows)


class TestLogStartupReport:
    def test_the_banner_and_the_redacted_config_are_logged(
        self, caplog, mocker, tmp_path
    ) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(
            yaml.safe_dump(
                {
                    "network": {
                        "backends": {
                            "telegram": {"url": "socks5://u:pw@proxy.example:1080"}
                        }
                    },
                    "vulquantafs": {
                        "users": {"alice": {"password": "topsecret"}},
                        "jwt": {"secret": "jwtsecret"},
                    },
                }
            )
        )
        mocker.patch.object(
            startup_report, "get_config_file_path", return_value=str(path)
        )
        config = Config.from_dict(current_layout())

        with caplog.at_level(logging.INFO):
            log_startup_report(config)

        assert "config (redacted):" in caplog.text
        assert "topsecret" not in caplog.text
        assert "jwtsecret" not in caplog.text
        assert "socks5://u:<redacted>@proxy.example:1080" in caplog.text

    def test_an_unreadable_config_is_reported_not_raised(
        self, caplog, mocker, tmp_path
    ) -> None:
        path = tmp_path / "config.yaml"
        path.write_text("this: [is: not: yaml")
        mocker.patch.object(
            startup_report, "get_config_file_path", return_value=str(path)
        )
        config = Config.from_dict(current_layout())

        with caplog.at_level(logging.INFO):
            log_startup_report(config)

        assert "could not re-read the file" in caplog.text

    def test_a_missing_config_file_is_reported_not_raised(
        self, caplog, mocker, tmp_path
    ) -> None:
        mocker.patch.object(
            startup_report,
            "get_config_file_path",
            return_value=str(tmp_path / "gone.yaml"),
        )
        config = Config.from_dict(current_layout())

        with caplog.at_level(logging.INFO):
            log_startup_report(config)

        assert "could not re-read the file" in caplog.text

    def test_a_config_path_is_not_invented(self, caplog, mocker) -> None:
        mocker.patch.object(startup_report, "get_config_file_path", return_value="")
        config = Config.from_dict(current_layout())

        with caplog.at_level(logging.INFO):
            log_startup_report(config)

        assert "config (redacted):" not in caplog.text


class TestProxyPublicIp:
    def test_the_answer_becomes_the_ip(self, mocker) -> None:
        response = MagicMock()
        response.text = "203.0.113.7\n"
        session = MagicMock()
        session.get.return_value = response
        mocker.patch.object(startup_report, "requests_session", return_value=session)
        proxy = MagicMock()

        assert proxy_public_ip(proxy) == "203.0.113.7"
        session.close.assert_called_once()

    def test_a_failed_lookup_reports_itself(self, mocker) -> None:
        import requests

        session = MagicMock()
        session.get.side_effect = requests.RequestException("no route")
        mocker.patch.object(startup_report, "requests_session", return_value=session)

        assert proxy_public_ip(MagicMock()).startswith("unavailable (no route)")

    def test_an_unexpected_answer_is_not_echoed(self, mocker) -> None:
        response = MagicMock()
        response.text = "<html>blocked</html>\nsecond line"
        session = MagicMock()
        session.get.return_value = response
        mocker.patch.object(startup_report, "requests_session", return_value=session)

        assert proxy_public_ip(MagicMock()) == "unavailable (unexpected response)"

    def test_an_empty_answer_is_not_an_ip(self, mocker) -> None:
        response = MagicMock()
        response.text = "   "
        session = MagicMock()
        session.get.return_value = response
        mocker.patch.object(startup_report, "requests_session", return_value=session)

        assert proxy_public_ip(MagicMock()) == "unavailable (unexpected response)"


class TestLogProxyEgress:
    async def test_no_proxy_means_no_lookup(self, mocker) -> None:
        lookup = mocker.patch.object(startup_report, "proxy_public_ip")
        config = Config.from_dict(current_layout())

        await log_proxy_egress(config)

        lookup.assert_not_called()

    async def test_every_proxied_platform_reports_its_exit_ip(
        self, caplog, mocker
    ) -> None:
        data = current_layout()
        data["network"] = {"backends": {"telegram": "socks5://proxy.example:1080"}}
        config = Config.from_dict(data)
        mocker.patch.object(
            startup_report, "proxy_public_ip", return_value="203.0.113.7"
        )

        with caplog.at_level(logging.INFO):
            await log_proxy_egress(config)

        assert "telegram public ip: 203.0.113.7" in caplog.text


class TestSmallHelpers:
    def test_the_commit_is_read_from_the_environment_first(self, mocker) -> None:
        mocker.patch.dict("os.environ", {"VULQUANTAFS_COMMIT": "abcdef1234567890"})

        assert _commit() == "abcdef123456"

    def test_an_empty_commit_falls_through_to_git(self, mocker) -> None:
        mocker.patch.dict("os.environ", {"VULQUANTAFS_COMMIT": ""})
        completed = MagicMock(returncode=1, stdout="")
        mocker.patch.object(startup_report.subprocess, "run", return_value=completed)

        assert _commit() == "unknown"

    def test_the_uptime_is_formatted_from_seconds(self, mocker) -> None:
        mocker.patch.object(
            startup_report, "_read_first", return_value="90061.42 100.0\n"
        )

        assert _uptime() == "1d 1h 1m"

    def test_a_missing_uptime_file_has_no_answer(self, mocker) -> None:
        mocker.patch.object(startup_report, "_read_first", return_value=None)

        assert _uptime() is None

    def test_an_unlimited_cgroup_is_not_a_limit(self, mocker) -> None:
        mocker.patch.object(startup_report, "_read_first", return_value=None)
        mocker.patch("builtins.open", side_effect=OSError("missing"))

        assert _cgroup_memory_limit() is None

    def test_a_cgroup_limit_is_returned(self, mocker) -> None:
        handle = mocker.mock_open(read_data="1073741824\n")
        mocker.patch("builtins.open", handle)

        assert _cgroup_memory_limit() == 1073741824
