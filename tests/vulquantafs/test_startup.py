"""Startup banner: information present, secrets absent (issue #30, section 5)."""

from types import SimpleNamespace

from vulquantafs.config_ext import parse_ext_config
from vulquantafs.startup import collect_system_info, format_banner


def _fake_config():
    github_store = SimpleNamespace(type=SimpleNamespace(value="github_repo"))
    filesystem = SimpleNamespace(metadata_stores=[github_store])
    return SimpleNamespace(
        uses_backend={"telegram": True, "discord": False},
        filesystems={"drive": filesystem},
        stores={"tg-main": object()},
    )


RAW = {
    "backends": {
        "telegram": {
            "api_hash": "HASHSECRET",
            "bot": {"token": "BOTSECRET", "session_file": "bot.session"},
        }
    },
    "network": {
        "backends": {
            "telegram": {
                "proxy": "socks5h://alice:s3cr3t@proxy.example.com:1080",
                "kill_switch": True,
            }
        }
    },
    "vulquantafs": {
        "memory": {"max_mb": 512},
        "users": {"alice": {"password": "alicepw", "admin": True}},
        "jwt": {"secret": "JWTSECRET"},
    },
}


def test_banner_shows_system_software_and_routes_without_secrets():
    ext = parse_ext_config(RAW)
    banner = format_banner(_fake_config(), ext, raw=RAW)
    for expected in (
        "VulquantaFS",
        "System",
        "Software",
        "512 MiB",
        "telegram",
        "github",
        "socks5h://<redacted>@proxy.example.com:1080",
        "kill switch on",
        "<redacted>",
    ):
        assert expected in banner
    for secret in ("HASHSECRET", "BOTSECRET", "s3cr3t", "alicepw", "JWTSECRET"):
        assert secret not in banner


def test_collect_system_info_reports_the_documented_fields():
    info = collect_system_info()
    assert set(info) == {"os", "kernel", "arch", "cpu", "ram_total", "python"}
    assert info["python"]
    assert info["os"]
