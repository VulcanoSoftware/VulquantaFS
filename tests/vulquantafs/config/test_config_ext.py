"""Additive config parsing and central redaction (issue #30)."""

import pytest
from vulquantafs.config_ext import REDACTED, parse_ext_config, redact_config


class TestParseExtConfig:
    def test_empty_config_means_direct_everywhere(self):
        ext = parse_ext_config({})
        for service in ("telegram", "discord", "github", "gitlab"):
            backend = ext.network.for_service(service)
            assert backend.proxy is None
            assert backend.kill_switch is False
        assert ext.memory.max_mb is None
        assert ext.admins == frozenset()

    def test_per_service_proxies_and_kill_switches(self):
        ext = parse_ext_config(
            {
                "network": {
                    "backends": {
                        "telegram": {
                            "proxy": "socks5h://proxy.example.com:1080",
                            "kill_switch": True,
                        },
                        "discord": {"proxy": "http://proxy.example.com:3128"},
                    }
                }
            }
        )
        assert ext.network.for_service("telegram").proxy == "socks5h://proxy.example.com:1080"
        assert ext.network.for_service("telegram").kill_switch is True
        assert ext.network.for_service("discord").kill_switch is False
        assert ext.network.for_service("github").proxy is None

    def test_global_kill_switch_is_only_a_default(self):
        ext = parse_ext_config(
            {
                "network": {
                    "kill_switch": True,
                    "backends": {
                        "telegram": {"proxy": "socks5://h:1080"},
                        "discord": {
                            "proxy": "socks5://h:1080",
                            "kill_switch": False,
                        },
                    },
                }
            }
        )
        assert ext.network.for_service("telegram").kill_switch is True
        assert ext.network.for_service("discord").kill_switch is False

    def test_shorthand_string_backend_is_a_proxy_url(self):
        ext = parse_ext_config(
            {"network": {"backends": {"github": "https://proxy.example.com:8080"}}}
        )
        assert ext.network.for_service("github").proxy == "https://proxy.example.com:8080"

    def test_unknown_service_is_rejected_before_parsing_urls(self):
        with pytest.raises(ValueError, match="unknown service"):
            parse_ext_config({"network": {"backends": {"slack": {"proxy": "not-a-url"}}}})

    def test_unsupported_scheme_and_https_for_telegram_are_rejected(self):
        with pytest.raises(ValueError, match="scheme"):
            parse_ext_config({"network": {"backends": {"github": {"proxy": "ftp://h:21"}}}})
        with pytest.raises(ValueError, match="https"):
            parse_ext_config(
                {"network": {"backends": {"telegram": {"proxy": "https://h:8080"}}}}
            )

    def test_non_boolean_kill_switch_is_rejected(self):
        # "false" as a string must not become truthy (the classic bug).
        with pytest.raises(ValueError, match="true or false"):
            parse_ext_config(
                {
                    "network": {
                        "backends": {
                            "github": {"proxy": "http://h:3128", "kill_switch": "false"}
                        }
                    }
                }
            )

    def test_memory_budget_validation(self):
        ext = parse_ext_config({"vulquantafs": {"memory": {"max_mb": 512}}})
        assert ext.memory.max_mb == 512
        assert ext.memory.max_bytes == 512 * 1024 * 1024
        for bad in (True, "512", 0, -1, 1.5):
            with pytest.raises(ValueError, match="max_mb"):
                parse_ext_config({"vulquantafs": {"memory": {"max_mb": bad}}})

    def test_legacy_block_names_are_accepted(self):
        ext = parse_ext_config({"tgdcfs": {"memory": {"max_mb": 256}}})
        assert ext.memory.max_mb == 256

    def test_admins_require_a_real_true(self):
        ext = parse_ext_config(
            {
                "vulquantafs": {
                    "users": {
                        "alice": {"password": "x", "admin": True},
                        "bob": {"password": "y"},
                    }
                }
            }
        )
        assert ext.admins == frozenset({"alice"})
        assert ext.is_admin("alice")
        assert not ext.is_admin("bob")
        assert not ext.is_admin(None)
        with pytest.raises(ValueError, match="true or false"):
            parse_ext_config(
                {"vulquantafs": {"users": {"carol": {"admin": "false"}}}}
            )


class TestRedactConfig:
    def test_all_secret_shapes_are_redacted(self):
        raw = {
            "backends": {
                "telegram": {
                    "api_hash": "HASHSECRET",
                    "bot": {
                        "token": "BOTSECRET",
                        "tokens": ["T1", "T2"],
                        "session_file": "bot.session",
                    },
                },
                "discord": {"bot_tokens": ["DSECRET"]},
            },
            "network": {
                "backends": {
                    "telegram": {
                        "proxy": "socks5h://alice:s3cr3t@proxy.example.com:1080"
                    }
                }
            },
            "vulquantafs": {
                "users": {"bob": {"password": "bobpw", "admin": True}},
                "jwt": {"secret": "JWTSECRET"},
                "encryption": {
                    "passphrase_env": "MY_SECRET_ENV",
                    "passphrase": "inlinepw",
                },
            },
        }
        redacted = redact_config(raw)
        text = str(redacted)
        for secret in (
            "HASHSECRET",
            "BOTSECRET",
            "T1",
            "T2",
            "DSECRET",
            "s3cr3t",
            "bobpw",
            "JWTSECRET",
            "inlinepw",
        ):
            assert secret not in text
        # The singular bot token is the classic leak; pin it explicitly.
        assert redacted["backends"]["telegram"]["bot"]["token"] == REDACTED
        assert redacted["network"]["backends"]["telegram"]["proxy"] == (
            "socks5h://<redacted>@proxy.example.com:1080"
        )
        # Non-secrets survive: env var names, session files, admin flags.
        assert redacted["vulquantafs"]["encryption"]["passphrase_env"] == "MY_SECRET_ENV"
        assert redacted["backends"]["telegram"]["bot"]["session_file"] == "bot.session"
        assert redacted["vulquantafs"]["users"]["bob"]["admin"] is True
        # The input was not mutated.
        assert raw["backends"]["telegram"]["bot"]["token"] == "BOTSECRET"
