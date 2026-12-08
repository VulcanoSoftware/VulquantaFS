"""The startup report: specs, outbound routes and the redacted config."""

import logging
import platform

import yaml

from tests.vulquantafs.config.test_stores import current_layout
from vulquantafs.config import Config, ProxyConfig
from vulquantafs.utils import startup_report
from vulquantafs.utils.startup_report import (
    _cgroup_memory_limit,
    _commit,
    _cpu_core_counts,
    _cpu_model,
    log_startup_report,
    outbound_routes,
    proxy_public_ip,
    proxy_public_ip_lines,
    redact_secrets,
    render_startup_banner,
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

    def test_a_single_bot_token_is_masked_too(self):
        data = {"backends": {"telegram": {"bot": {"token": "123:abcdef"}}}}

        out = redact_secrets(data)

        assert out["backends"]["telegram"]["bot"]["token"] == "<redacted>"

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

    def test_a_proxy_url_keeps_its_address_but_loses_its_credentials(self):
        data = {"backends": {"telegram": "socks5://user:pw@127.0.0.1:1080"}}

        out = redact_secrets(data)

        assert out["backends"]["telegram"] == "socks5://<redacted>@127.0.0.1:1080"

    def test_a_proxy_url_with_a_bare_username_loses_it_too(self):
        data = {"backends": {"telegram": "socks5://user@127.0.0.1:1080"}}

        out = redact_secrets(data)

        assert out["backends"]["telegram"] == "socks5://<redacted>@127.0.0.1:1080"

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
        assert any(line.startswith("kernel: ") for line in lines)
        assert any(line.startswith("architecture: ") for line in lines)
        assert any(line.startswith("cpu: ") for line in lines)
        assert any(line.startswith("cpus: ") for line in lines)
        assert any(line.startswith("memory: ") for line in lines)
        assert any(line.startswith("python: ") for line in lines)
        assert any(line.startswith("vulquantafs: ") for line in lines)
        assert any(line.startswith("commit: ") for line in lines)
        assert any(line.startswith("config: ") for line in lines)


class TestProxyPublicIp:
    def test_the_ip_is_read_through_the_proxy(self, mocker):
        proxy = ProxyConfig.from_dict("socks5h://127.0.0.1:40000")
        assert proxy is not None
        session = mocker.patch(
            "vulquantafs.utils.startup_report.requests_session"
        ).return_value
        session.get.return_value.text = "203.0.113.7\n"

        assert proxy_public_ip(proxy) == "203.0.113.7"
        assert session.get.call_args.args[0] == "https://ifconfig.me"

    def test_a_failing_fetch_names_itself_instead_of_guessing(self, mocker):
        proxy = ProxyConfig.from_dict("socks5h://127.0.0.1:40000")
        assert proxy is not None
        import requests as requests_module

        session = mocker.patch(
            "vulquantafs.utils.startup_report.requests_session"
        ).return_value
        session.get.side_effect = requests_module.ConnectTimeout("refused")

        assert "unavailable" in proxy_public_ip(proxy)

    def test_only_proxied_platforms_get_a_public_ip_line(self, mocker):
        mocker.patch(
            "vulquantafs.utils.startup_report.proxy_public_ip",
            return_value="203.0.113.7",
        )
        config = Config.from_dict(current_layout())

        assert proxy_public_ip_lines(config) == []

        data = current_layout()
        data["network"] = {"backends": {"telegram": "socks5h://127.0.0.1:40000"}}
        config = Config.from_dict(data)

        assert proxy_public_ip_lines(config) == ["telegram public ip: 203.0.113.7"]


class TestHardwareDetails:
    def test_an_arm_cpuinfo_names_its_model(self, tmp_path):
        cpuinfo = tmp_path / "cpuinfo"
        cpuinfo.write_text("processor\t: 0\nModel\t\t: Raspberry Pi 5\n")

        assert _cpu_model(str(cpuinfo)) == "Raspberry Pi 5"

    def test_a_cpuinfo_without_a_model_falls_back_to_python(self, tmp_path):
        cpuinfo = tmp_path / "cpuinfo"
        cpuinfo.write_text("processor\t: 0\n")

        assert _cpu_model(str(cpuinfo)) in (platform.processor() or None, None)

    def test_cores_times_sockets_make_the_core_count(self, tmp_path):
        cpuinfo = tmp_path / "cpuinfo"
        cpuinfo.write_text(
            "physical id\t: 0\ncpu cores\t: 4\n" "physical id\t: 1\ncpu cores\t: 4\n"
        )

        counts = _cpu_core_counts(str(cpuinfo))

        assert counts is not None and counts[0] == 8

    def test_a_cpuinfo_without_core_names_reports_nothing(self, tmp_path):
        cpuinfo = tmp_path / "cpuinfo"
        cpuinfo.write_text("processor\t: 0\n")

        assert _cpu_core_counts(str(cpuinfo)) is None

    def test_the_cgroup_v2_limit_is_read_when_it_is_set(self, tmp_path):
        v2 = tmp_path / "memory.max"
        v2.write_text("1073741824\n")
        missing = tmp_path / "missing"

        assert _cgroup_memory_limit(str(v2), str(missing)) == 1073741824

    def test_an_unlimited_cgroup_reports_no_limit(self, tmp_path):
        v2 = tmp_path / "memory.max"
        v2.write_text("max\n")
        v1 = tmp_path / "memory.limit_in_bytes"
        v1.write_text(str(1 << 60))

        assert _cgroup_memory_limit(str(v2), str(v1)) is None


class TestCommit:
    def test_the_baked_commit_is_truncated_to_the_tag_length(self, monkeypatch):
        monkeypatch.setenv(
            "VULQUANTAFS_COMMIT", "4debec78c4640000000000000000000000000000"
        )

        assert _commit() == "4debec78c464"

    def test_a_repo_checkout_falls_back_to_git(self, monkeypatch):
        monkeypatch.delenv("VULQUANTAFS_COMMIT", raising=False)

        assert len(_commit()) == 12


class TestStartupBanner:
    def test_the_logo_and_the_specs_share_one_line_each(self):
        config = Config.from_dict(current_layout())

        banner = render_startup_banner(config)

        assert any("██╗" in line and "host: " in line for line in banner)
        assert any("VulquantaFS" in line for line in banner)
        assert any("outbound routes:" in line for line in banner)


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

        monkeypatch.setattr(
            startup_report, "proxy_public_ip", lambda proxy: "203.0.113.7"
        )

        with caplog.at_level(logging.INFO, logger=startup_report.__name__):
            log_startup_report(config)

        text = "\n".join(record.getMessage() for record in caplog.records)
        assert "python: " in text
        assert "telegram: via socks5h://127.0.0.1:40000" in text
        assert "user" not in text.split("telegram: via")[1].splitlines()[0]
        assert "telegram public ip: 203.0.113.7" in text
        assert "api_hash" in text
        assert "hash123" not in text
        assert "pw@127.0.0.1" not in text
