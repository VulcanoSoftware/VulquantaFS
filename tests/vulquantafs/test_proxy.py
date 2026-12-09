"""The proxies block: parsing, per-service assignments and the kill
switch."""

import pytest

from aiohttp import BasicAuth
from typing import cast

from vulquantafs.config import Config
from vulquantafs.proxy import (
    ProxyEntry,
    ProxyKillSwitchError,
    ProxySettings,
)


def make_settings(**overrides):
    data = {
        "entries": {
            "main": {
                "scheme": "socks5",
                "host": "127.0.0.1",
                "port": 1080,
                "username": "user",
                "password": "pass",
            }
        },
        "services": {"telegram": "main"},
    }
    data.update(overrides)
    return ProxySettings.from_dict(data)


class TestFromDict:
    def test_an_empty_block_loads_as_no_settings(self):
        assert ProxySettings.from_dict(None) is None
        assert ProxySettings.from_dict({}) is None

    def test_entries_and_service_shorthand(self):
        settings = make_settings()

        entry = settings.entries["main"]
        assert entry.scheme == "socks5"
        assert entry.host == "127.0.0.1"
        assert entry.port == 1080
        assert entry.username == "user"
        assert entry.password == "pass"

        assignment = settings.for_service("telegram")
        assert assignment is not None
        assert assignment.entry is entry
        assert assignment.kill_switch is False

    def test_every_supported_scheme_is_accepted(self):
        for scheme in ("socks4", "socks5", "socks5h", "http", "https"):
            settings = make_settings(
                entries={
                    "p": {"scheme": scheme, "host": "h", "port": 1},
                },
                services={},
            )
            assert settings.entries["p"].scheme == scheme

    def test_a_scheme_is_normalized_to_lowercase(self):
        settings = make_settings(
            entries={"p": {"scheme": "SOCKS5H", "host": "h", "port": 1}},
            services={},
        )
        assert settings.entries["p"].scheme == "socks5h"

    @pytest.mark.parametrize("scheme", ["socks", "ftp"])
    def test_an_unknown_scheme_is_rejected(self, scheme):
        with pytest.raises(ValueError, match="scheme"):
            make_settings(
                entries={"p": {"scheme": scheme, "host": "h", "port": 1}}, services={}
            )

    def test_a_service_without_a_defined_proxy_is_rejected(self):
        with pytest.raises(ValueError, match="not defined"):
            make_settings(services={"telegram": "missing"})

    def test_an_unknown_service_is_rejected(self):
        with pytest.raises(ValueError, match="unknown service"):
            make_settings(services={"twitter": "main"})

    def test_a_bad_port_is_rejected(self):
        with pytest.raises(ValueError, match="port"):
            make_settings(
                entries={"p": {"scheme": "socks5", "host": "h", "port": 99999}}
            )

    def test_full_form_carries_a_per_service_kill_switch(self):
        settings = make_settings(
            services={"telegram": {"proxy": "main", "kill_switch": True}}
        )
        assert settings.for_service("telegram").kill_switch is True
        assert settings.kill_switch is False

    def test_the_global_kill_switch_is_inherited(self):
        settings = make_settings(kill_switch=True)
        assert settings.for_service("telegram").kill_switch is True


class TestProxyEntry:
    def test_the_url_carries_the_credentials(self):
        entry = ProxyEntry(
            name="main",
            scheme="socks5h",
            host="h",
            port=1080,
            username="u",
            password="p",
        )
        assert entry.url == "socks5h://u:p@h:1080"
        # Logs never see the credentials.
        assert entry.masked == "socks5h://h:1080"

    def test_socks5h_is_socks5_with_remote_dns(self):
        entry = ProxyEntry(name="p", scheme="socks5h", host="h", port=1)
        assert entry._remote_dns is True
        assert entry._socks_scheme == "socks5"
        assert entry.socks_url == "socks5://h:1"
        assert entry.pyrogram_proxy() == {
            "scheme": "socks5",
            "hostname": "h",
            "port": 1,
        }

    def test_telethon_proxy_shape(self):
        entry = ProxyEntry(
            name="p",
            scheme="socks5",
            host="h",
            port=1080,
            username="u",
            password="p",
        )
        assert entry.telethon_proxy() == {
            "proxy_type": "socks5",
            "addr": "h",
            "port": 1080,
            "rdns": False,
            "username": "u",
            "password": "p",
        }

    def test_discord_http_proxy_args(self):
        entry = ProxyEntry(
            name="p",
            scheme="http",
            host="h",
            port=8080,
            username="u",
            password="p",
        )
        kwargs = entry.discord_proxy_kwargs()
        assert kwargs["proxy"] == "http://h:8080"
        auth = cast(BasicAuth, kwargs["proxy_auth"])
        assert auth.login == "u"

    def test_discord_socks_proxy_needs_a_connector(self):
        entry = ProxyEntry(name="p", scheme="socks4", host="h", port=1)
        assert entry.discord_proxy_kwargs() == {}

    def test_an_unreachable_proxy_is_not_reachable(self):
        entry = ProxyEntry(name="p", scheme="socks5", host="127.0.0.1", port=1)
        assert entry.is_reachable(timeout=0.2) is False


class TestKillSwitch:
    def test_a_down_proxy_with_the_kill_switch_on_fails_closed(self):
        entry = ProxyEntry(name="p", scheme="socks5", host="127.0.0.1", port=1)
        from vulquantafs.proxy import ServiceProxy

        assignment = ServiceProxy(service="telegram", entry=entry, kill_switch=True)
        with pytest.raises(ProxyKillSwitchError, match="kill switch"):
            assignment.assert_reachable()

    def test_a_reachable_proxy_passes(self):
        import socket

        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
            entry = ProxyEntry(name="p", scheme="socks5", host="127.0.0.1", port=port)
            from vulquantafs.proxy import ServiceProxy

            ServiceProxy(
                service="telegram", entry=entry, kill_switch=True
            ).assert_reachable()


class TestConfigIntegration:
    def test_the_config_loads_the_proxies_block(self):
        config = Config.from_dict(
            {
                "backends": {
                    "telegram": {
                        "api_id": 1,
                        "api_hash": "h",
                        "bot": {"token": "t", "session_file": "s"},
                    }
                },
                "stores": {"tg": {"backend": "telegram", "channel": "-1"}},
                "filesystems": {"fs": {"primary": "tg"}},
                "vulquantafs": {
                    "users": {},
                    "jwt": {"secret": "s", "algorithm": "HS256", "life": 1},
                    "server": {"host": "0.0.0.0", "port": 1},
                },
                "proxies": {
                    "kill_switch": True,
                    "entries": {"main": {"scheme": "socks5h", "host": "h", "port": 1}},
                    "services": {"telegram": "main"},
                },
            }
        )
        assert config.proxies is not None
        assert config.proxies.kill_switch is True
        assignment = config.proxies.for_service("telegram")
        assert assignment is not None
        assert assignment.kill_switch is True
        assert assignment.entry.scheme == "socks5h"

    def test_a_config_without_proxies_loads_as_before(self):
        config = Config.from_dict(
            {
                "backends": {
                    "telegram": {
                        "api_id": 1,
                        "api_hash": "h",
                        "bot": {"token": "t", "session_file": "s"},
                    }
                },
                "stores": {"tg": {"backend": "telegram", "channel": "-1"}},
                "filesystems": {"fs": {"primary": "tg"}},
                "vulquantafs": {
                    "users": {},
                    "jwt": {"secret": "s", "algorithm": "HS256", "life": 1},
                    "server": {"host": "0.0.0.0", "port": 1},
                },
            }
        )
        assert config.proxies is None
