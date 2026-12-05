import asyncio

import pytest

from vulquantafs.config import ProxyConfig
from vulquantafs.utils.proxy import (
    aiohttp_connector,
    aiohttp_request_proxy,
    apply_github_proxy,
    discord_proxy_kwargs,
    pyrogram_proxy,
    requests_session,
    telethon_proxy,
    urllib3_proxy_manager,
    verify_proxy,
)


class TestClientProxies:
    def test_a_direct_connection_gives_no_proxy_at_all(self):
        assert telethon_proxy(None) is None
        assert pyrogram_proxy(None) is None
        assert aiohttp_connector(None) is None
        assert aiohttp_request_proxy(None) is None
        assert discord_proxy_kwargs(None) == {}
        session = requests_session(None)
        assert session.proxies == {}

    def test_telethon_gets_the_proxy_tuple(self):
        proxy = ProxyConfig(url="socks5://user:pass@proxy.example:1080")

        assert telethon_proxy(proxy) == (
            "socks5",
            "proxy.example",
            1080,
            True,
            "user",
            "pass",
        )

    def test_pyrogram_gets_the_proxy_dict(self):
        proxy = ProxyConfig(url="socks5://user:pass@proxy.example:1080")

        assert pyrogram_proxy(proxy) == {
            "scheme": "socks5",
            "hostname": "proxy.example",
            "port": 1080,
            "username": "user",
            "password": "pass",
        }

    @pytest.mark.asyncio
    async def test_socks_ride_the_aiohttp_connector(self):
        for scheme in ("socks4", "socks5"):
            proxy = ProxyConfig(url=f"{scheme}://proxy.example:1080")
            connector = aiohttp_connector(proxy)

            assert connector is not None
            assert aiohttp_request_proxy(proxy) is None
            await connector.close()

    def test_socks5h_resolves_dns_at_the_proxy(self):
        proxy = ProxyConfig(url="socks5h://user:pass@proxy.example:1080")

        assert telethon_proxy(proxy) == (
            "socks5",
            "proxy.example",
            1080,
            True,
            "user",
            "pass",
        )
        assert pyrogram_proxy(proxy) == {
            "scheme": "socks5",
            "hostname": "proxy.example",
            "port": 1080,
            "username": "user",
            "password": "pass",
        }
        assert requests_session(proxy).proxies == {
            "http": proxy.url,
            "https": proxy.url,
        }

    @pytest.mark.asyncio
    async def test_socks5h_rides_the_aiohttp_connector(self):
        proxy = ProxyConfig(url="socks5h://proxy.example:1080")
        connector = aiohttp_connector(proxy)

        assert connector is not None
        assert aiohttp_request_proxy(proxy) is None
        await connector.close()

    def test_socks5h_gets_a_socks_pool_manager(self):
        from urllib3.contrib.socks import SOCKSProxyManager

        proxy = ProxyConfig(url="socks5h://proxy.example:1080")

        assert type(urllib3_proxy_manager(proxy)) is SOCKSProxyManager

    def test_http_proxies_ride_the_request_level_proxy(self):
        for scheme in ("http", "https"):
            proxy = ProxyConfig(url=f"{scheme}://proxy.example:8080")

            assert aiohttp_connector(proxy) is None
            assert aiohttp_request_proxy(proxy) == proxy.url

    @pytest.mark.asyncio
    async def test_discord_routes_http_and_socks_differently(self):
        http = ProxyConfig(url="http://proxy.example:8080")
        socks = ProxyConfig(url="socks5://proxy.example:1080")

        assert discord_proxy_kwargs(http) == {"proxy": http.url}
        connector = discord_proxy_kwargs(socks)["connector"]
        assert type(connector).__name__ == "ProxyConnector"
        await connector.close()

    def test_requests_session_carries_the_proxy(self):
        proxy = ProxyConfig(url="http://proxy.example:8080")

        assert requests_session(proxy).proxies == {
            "http": proxy.url,
            "https": proxy.url,
        }

    def test_the_github_client_is_routed_through_the_proxy(self, mocker):
        pytest.importorskip("github")
        proxy = ProxyConfig(url="http://user:pass@proxy.example:8080")
        requester = mocker.Mock()
        requester._Requester__scheme = "https"
        client = mocker.Mock()
        client._Github__requester = requester

        apply_github_proxy(client, proxy)

        session = requester._Requester__connectionClass("api.github.com").session
        assert session.proxies == {"http": proxy.url, "https": proxy.url}


class TestVerifyProxy:
    @staticmethod
    async def _accept(_, writer):
        writer.close()

    @pytest.mark.asyncio
    async def test_a_reachable_proxy_passes(self):
        server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            proxy = ProxyConfig(url=f"socks5://127.0.0.1:{port}")

            await verify_proxy(proxy)
        finally:
            server.close()
            await server.wait_closed()

    @pytest.mark.asyncio
    async def test_an_unreachable_proxy_fails(self):
        proxy = ProxyConfig(url="socks5://127.0.0.1:9")

        with pytest.raises(ConnectionError, match="is unreachable"):
            await verify_proxy(proxy)

    @pytest.mark.asyncio
    async def test_an_unreachable_loopback_proxy_hints_at_the_host(self):
        proxy = ProxyConfig(url="socks5h://127.0.0.1:9")

        with pytest.raises(ConnectionError, match="host.docker.internal"):
            await verify_proxy(proxy)

    @pytest.mark.asyncio
    async def test_an_unresolvable_host_docker_internal_hints_at_add_host(self):
        proxy = ProxyConfig(url="socks5h://host.docker.internal:40000")

        with pytest.raises(ConnectionError, match="--add-host="):
            await verify_proxy(proxy)

    @pytest.mark.asyncio
    async def test_an_unreachable_remote_proxy_has_no_loopback_hint(self):
        proxy = ProxyConfig(url="socks5://proxy.example:9")

        with pytest.raises(ConnectionError, match="is unreachable") as excinfo:
            await verify_proxy(proxy)

        assert "host.docker.internal" not in str(excinfo.value)
