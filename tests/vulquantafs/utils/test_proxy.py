"""Every client library must really go through the configured proxy."""

import asyncio
import logging
from collections import defaultdict
from typing import Any

import pytest
from github import Github
from pyrogram.connection.transport.tcp.tcp import TCP
from telethon.network import ConnectionTcpFull

from tests.fakes.proxy import FakeProxy
from vulquantafs.config import (
    Config,
    GithubRepoConfig,
    GitlabRepoConfig,
    NetworkConfig,
    ProxyConfig,
)
from vulquantafs.core.repository.impl.metadata.github_document import (
    GithubDocumentMetadataRepository,
)
from vulquantafs.core.repository.impl.metadata.gitlab_repo import (
    GitlabRepoMetadataRepository,
)
from vulquantafs.core.repository.impl.metadata.gitlab_tree import GitlabRepository
from vulquantafs.utils.proxy import (
    aiohttp_connector,
    aiohttp_request_proxy,
    apply_github_proxy,
    check_kill_switch,
    discord_client_options,
    network_targets,
    pyrogram_proxy,
    requests_session,
    telethon_proxy,
    verify_proxy,
)

AUTH = ("us er", "p@ss:w/rd#?")
SCHEMES = ["socks5", "socks5h", "socks4", "http"]


def config_for(proxy: FakeProxy, scheme: str) -> ProxyConfig:
    # socks4 knows no password.
    auth = None if scheme == "socks4" else proxy.auth
    return ProxyConfig(scheme, "127.0.0.1", proxy.port, *(auth or (None, None)))


@pytest.fixture(autouse=True)
def poisoned_environment(monkeypatch):
    """Proxy variables of the host must never replace the configured proxy."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
        monkeypatch.setenv(name.lower(), "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "*")


class TestProxyConfig:
    def test_a_url_survives_percent_encoding(self):
        original = ProxyConfig("socks5", "proxy.example", 1080, *AUTH)

        assert ProxyConfig.from_url(original.url()) == original

    def test_ipv6_hosts_keep_their_brackets(self):
        proxy = ProxyConfig.from_url("socks5://[2001:db8::1]:1080")

        assert proxy.host == "2001:db8::1"
        assert proxy.url() == "socks5://[2001:db8::1]:1080"

    def test_the_password_never_shows_up(self):
        proxy = ProxyConfig.from_url("http://user:hunter2@proxy.example:8080")

        assert proxy.display() == "http://user:***@proxy.example:8080"
        assert "hunter2" not in repr(proxy)

    @pytest.mark.parametrize(
        "url",
        [
            "proxy.example:1080",
            "ftp://proxy.example:21",
            "socks5://proxy.example",
            "socks5://proxy.example:0",
            "socks5://proxy.example:70000",
            "socks5://user:hunter2#x@proxy.example:1080",
            "socks5://user:hunter2/x@proxy.example:1080",
        ],
    )
    def test_invalid_urls_are_refused_without_echoing_them(self, url):
        with pytest.raises(ValueError) as caught:
            ProxyConfig.from_url(url)

        assert "hunter2" not in str(caught.value)


class TestNetworkConfig:
    def test_both_spellings_and_empty_entries(self):
        network = NetworkConfig.from_dict(
            {
                "backends": {
                    "telegram": "socks5://a.example:1",
                    "discord": {"url": "http://b.example:2"},
                    "github": "",
                    "gitlab": None,
                }
            }
        )

        assert network.telegram and network.telegram.host == "a.example"
        assert network.discord and network.discord.host == "b.example"
        assert network.github is None and network.gitlab is None
        assert network.kill_switch is False

    @pytest.mark.parametrize(
        "block",
        [
            {"killswitch": True},
            {"kill_switch": "false"},
            {"backends": {"telegarm": "socks5://a.example:1"}},
            {"backends": {"discord": {"uri": "socks5://a.example:1"}}},
            {"backends": {"discord": 5}},
            {"backends": {"telegram": "https://a.example:1"}},
        ],
    )
    def test_a_mistake_is_an_error_not_a_direct_connection(self, block):
        with pytest.raises(ValueError):
            NetworkConfig.from_dict(block)

    def test_the_config_carries_the_block(self):
        config = Config.from_dict(
            {**BASE, "network": {"backends": {"telegram": "socks5://a.example:1"}}}
        )

        assert config.network.telegram is not None


BASE = {
    "telegram": {
        "api_id": 1,
        "api_hash": "x",
        "bot": {"session_file": "bot.session", "token": "1:x"},
        "private_file_channel": "1001",
    },
    "tgfs": {
        "users": {},
        "metadata": {
            "1001": {
                "name": "default",
                "type": "github_repo",
                "github_repo": {"repo": "o/n", "commit": "m", "access_token": "t"},
            }
        },
        "jwt": {"secret": "s", "algorithm": "HS256", "life": 1},
        "server": {"host": "127.0.0.1", "port": 1},
    },
}


@pytest.mark.parametrize("scheme", SCHEMES)
async def test_telethon_connects_through_the_proxy(scheme):
    loggers: defaultdict = defaultdict(lambda: logging.getLogger("test"))
    with FakeProxy(auth=AUTH) as fake:
        connection = ConnectionTcpFull(
            "149.154.167.51",
            443,
            2,
            loggers=loggers,
            proxy=telethon_proxy(config_for(fake, scheme)),
        )
        with pytest.raises(Exception):
            await connection.connect(timeout=3)

    assert [r[1:] for r in fake.requests] == [("149.154.167.51", 443)]


@pytest.mark.parametrize("scheme", SCHEMES)
async def test_pyrogram_connects_through_the_proxy(scheme):
    with FakeProxy(auth=AUTH) as fake:
        options: Any = pyrogram_proxy(config_for(fake, scheme))
        transport = TCP(False, options)
        with pytest.raises(Exception):
            await transport.connect(("149.154.167.51", 443))

    assert [r[1:] for r in fake.requests] == [("149.154.167.51", 443)]


# socks4/socks5 resolve discord.com locally, which a test must not depend on.
@pytest.mark.parametrize("scheme", ["socks5h", "http"])
async def test_discord_rest_goes_through_the_proxy(scheme):
    import discord

    with FakeProxy(auth=AUTH) as fake:
        client = discord.Client(
            intents=discord.Intents.none(),
            **discord_client_options(config_for(fake, scheme)),
        )
        try:
            with pytest.raises(Exception):
                await asyncio.wait_for(client.login("token"), 5)
        finally:
            await client.close()

    assert fake.requests and fake.requests[0][1:] == ("discord.com", 443)


@pytest.mark.parametrize("scheme", SCHEMES)
async def test_aiohttp_downloads_go_through_the_proxy(scheme):
    import aiohttp

    with FakeProxy(auth=AUTH) as fake:
        proxy = config_for(fake, scheme)
        async with aiohttp.ClientSession(connector=aiohttp_connector(proxy)) as s:
            with pytest.raises(Exception):
                await s.get(
                    "https://127.0.0.2/file", proxy=aiohttp_request_proxy(proxy)
                )

    assert fake.requests[0][1:] == ("127.0.0.2", 443)


@pytest.mark.parametrize("scheme", SCHEMES + ["socks5h"])
def test_requests_ignores_the_environment(scheme):
    with FakeProxy(auth=AUTH) as fake:
        session = requests_session(config_for(fake, scheme))
        try:
            session.get("https://127.0.0.2/x", timeout=3)
        except Exception:
            pass

    assert fake.requests[0][1:] == ("127.0.0.2", 443)


@pytest.mark.parametrize("scheme", ["socks5h", "http"])
def test_pygithub_goes_through_the_proxy(scheme):
    with FakeProxy(auth=AUTH) as fake:
        client = apply_github_proxy(
            Github("token", retry=None), config_for(fake, scheme)
        )
        with pytest.raises(Exception):
            client.get_repo("owner/name")

    assert fake.requests[0][1:] == ("api.github.com", 443)


async def test_the_github_metadata_store_uses_its_proxy():
    with FakeProxy() as fake:
        repo = GithubDocumentMetadataRepository(
            GithubRepoConfig.from_dict(
                {"repo": "o/n", "commit": "master", "access_token": "t"}
            ),
            proxy=config_for(fake, "socks5h"),
        )
        with pytest.raises(Exception):
            await repo.get()

    assert fake.requests and {r[1] for r in fake.requests} == {"api.github.com"}


def _gitlab_config() -> GitlabRepoConfig:
    return GitlabRepoConfig.from_dict(
        {
            "repo": "o/n",
            "branch": "master",
            "access_token": "t",
            "base_url": "https://gitlab.invalid",
        }
    )


@pytest.mark.parametrize("scheme", ["socks5h", "http"])
def test_the_gitlab_tree_client_uses_its_proxy(scheme):
    with FakeProxy() as fake:
        repo = GitlabRepository(_gitlab_config(), proxy=config_for(fake, scheme))
        with pytest.raises(Exception):
            repo._request("GET", "/repository/branches")

    assert fake.requests[0][1:] == ("gitlab.invalid", 443)


@pytest.mark.parametrize("scheme", ["socks5h", "http"])
async def test_the_gitlab_document_store_uses_its_proxy(scheme):
    with FakeProxy() as fake:
        repo = GitlabRepoMetadataRepository(
            _gitlab_config(), proxy=config_for(fake, scheme)
        )
        try:
            with pytest.raises(Exception):
                await repo.get()
        finally:
            await repo.close()

    assert fake.requests[0][1:] == ("gitlab.invalid", 443)


@pytest.mark.parametrize("scheme", SCHEMES)
async def test_verify_accepts_a_working_tunnel(scheme):
    with FakeProxy(auth=AUTH, accept=True) as fake:
        await verify_proxy(config_for(fake, scheme), [("127.0.0.2", 443, True)])

    assert fake.requests[0][1:] == ("127.0.0.2", 443)


@pytest.mark.parametrize("scheme", ["socks5", "http"])
async def test_verify_refuses_wrong_credentials(scheme):
    with FakeProxy(auth=AUTH, accept=True) as fake:
        wrong = ProxyConfig(scheme, "127.0.0.1", fake.port, "us er", "wrong")
        with pytest.raises(ConnectionError):
            await verify_proxy(wrong, [("127.0.0.2", 443, True)])


async def test_verify_refuses_a_proxy_that_cannot_reach_the_platform():
    with FakeProxy() as fake:
        with pytest.raises(ConnectionError):
            await verify_proxy(config_for(fake, "socks5"), [("127.0.0.2", 443, True)])


def test_targets_follow_what_the_deployment_uses():
    assert list(network_targets(Config.from_dict(BASE))) == ["telegram", "github"]


class TestKillSwitch:
    @staticmethod
    def config(kill_switch: bool, **backends: str) -> Config:
        return Config.from_dict(
            {**BASE, "network": {"kill_switch": kill_switch, "backends": backends}}
        )

    async def test_a_dead_proxy_stops_the_start_up(self):
        config = self.config(True, telegram="socks5://u:hunter2@127.0.0.1:9")

        with pytest.raises(SystemExit) as caught:
            await check_kill_switch(config)

        assert "refusing to start" in str(caught.value)
        assert "hunter2" not in str(caught.value)

    async def test_a_working_proxy_passes(self):
        with FakeProxy(accept=True) as fake:
            await check_kill_switch(
                self.config(True, telegram=f"socks5://127.0.0.1:{fake.port}")
            )

    async def test_a_proxy_of_an_unused_platform_is_not_checked(self):
        await check_kill_switch(self.config(True, discord="http://127.0.0.1:9"))

    async def test_switched_off_checks_nothing(self):
        await check_kill_switch(self.config(False, telegram="socks5://127.0.0.1:9"))
