import asyncio
import logging
import socket

import pytest

from tests.fakes.proxy_server import FakeProxy, echo_server
from vulquantafs import netproxy
from vulquantafs.netproxy import (
    NetworkConfig,
    ProxySpec,
    ProxyUnavailable,
    probe,
    verify_proxies,
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def clean_registry():
    yield
    netproxy.install(NetworkConfig())
    netproxy.reset_github_proxy()


class TestParsing:
    @pytest.mark.parametrize("scheme", ["socks4", "socks5", "socks5h", "http", "https"])
    def test_every_protocol_parses(self, scheme):
        spec = ProxySpec.parse(f"{scheme}://proxy.lan:1234")
        assert (spec.scheme, spec.host, spec.port) == (scheme, "proxy.lan", 1234)

    def test_credentials_are_percent_decoded_and_never_rendered(self):
        spec = ProxySpec.parse("socks5://us%40er:p%3Ass@h:1")
        assert (spec.username, spec.password) == ("us@er", "p:ss")
        for text in (str(spec), repr(spec), spec.url()):
            assert "p:ss" not in text and "p%3Ass" not in text
        assert "p%3Ass" in spec.url(with_password=True)

    def test_default_port_and_rdns(self):
        assert ProxySpec.parse("socks5h://h").port == 1080
        assert (
            ProxySpec.parse("socks5h://h").rdns
            and not ProxySpec.parse("socks5://h").rdns
        )

    @pytest.mark.parametrize(
        "bad",
        [
            "ftp://h:1",
            "h:1",
            "socks5://",
            "socks5://h:99999",
            "socks5://h:1/path",
            "socks4://u:p@h:1",
        ],
    )
    def test_bad_urls_are_rejected(self, bad):
        with pytest.raises(ValueError):
            ProxySpec.parse(bad)


class TestNetworkConfig:
    def test_absent_block_means_no_proxies(self):
        assert NetworkConfig.from_dict(None).proxies == {}
        assert NetworkConfig.from_dict({}).proxies == {}

    def test_per_service_assignment_with_different_protocols(self):
        net = NetworkConfig.from_dict(
            {
                "proxies": {
                    "telegram": {"url": "socks5h://u:p@a:1", "kill_switch": True},
                    "discord": {"protocol": "http", "host": "b", "port": 2},
                    "github": {"protocol": "https", "host": "c", "port": 3},
                    "gitlab": {"url": "socks4://d:4"},
                }
            }
        )
        assert {s: c.spec.scheme for s, c in net.proxies.items()} == {
            "telegram": "socks5h",
            "discord": "http",
            "github": "https",
            "gitlab": "socks4",
        }
        assert net.for_service("telegram").kill_switch is True  # type: ignore[union-attr]
        assert net.for_service("gitlab").kill_switch is False  # type: ignore[union-attr]  # independent

    def test_disabled_proxy_and_disabled_network(self):
        net = NetworkConfig.from_dict(
            {"proxies": {"telegram": {"url": "socks5://h", "enabled": False}}}
        )
        assert net.proxies == {}
        net = NetworkConfig.from_dict(
            {"enabled": False, "proxies": {"telegram": {"url": "socks5://h"}}}
        )
        assert net.proxies == {}

    @pytest.mark.parametrize(
        "block, message",
        [
            ({"proxies": {"slack": {"url": "socks5://h"}}}, "unknown service"),
            (
                {"proxies": {"telegram": {"url": "https://h"}}},
                "not supported for telegram",
            ),
            (
                {"proxies": {"discord": {"url": "https://h"}}},
                "not supported for discord",
            ),
            (
                {"proxies": {"telegram": {"url": "socks5://h", "kill_switch": "yes"}}},
                "true or false",
            ),
            ({"proxies": {"telegram": {"protocol": "socks5"}}}, "missing host"),
            (
                {"proxies": {"telegram": {"url": "socks5://h", "host": "x"}}},
                "either 'url' or",
            ),
            (
                {
                    "proxies": {
                        "telegram": {"protocol": "socks5", "host": "h", "port": 0}
                    }
                },
                "port",
            ),
            (
                {
                    "proxies": {
                        "telegram": {"protocol": "socks5", "host": "h", "password": "x"}
                    }
                },
                "needs a username",
            ),
            ({"bogus": 1}, "unknown key"),
        ],
    )
    def test_invalid_blocks_fail_loudly_without_leaking_secrets(self, block, message):
        with pytest.raises(ValueError, match=message) as exc:
            NetworkConfig.from_dict(block)
        assert "secret" not in str(exc.value)


class TestAdapters:
    def test_telethon_tuple(self):
        spec = ProxySpec.parse("socks5h://u:p@h:9")
        assert netproxy.telethon_proxy(spec) == ("socks5", "h", 9, True, "u", "p")
        assert netproxy.telethon_proxy(ProxySpec.parse("socks4://h:9"))[0] == "socks4"
        assert netproxy.telethon_proxy(ProxySpec.parse("http://h:9"))[0] == "http"

    def test_pyrogram_dict(self):
        assert netproxy.pyrogram_proxy(ProxySpec.parse("socks5://u:p@h:9")) == {
            "scheme": "socks5",
            "hostname": "h",
            "port": 9,
            "username": "u",
            "password": "p",
        }

    def test_requests_proxies_keep_the_scheme(self):
        assert (
            netproxy.requests_proxies(ProxySpec.parse("socks5h://h:9"))["https"]
            == "socks5h://h:9"
        )

    async def test_clients_get_the_proxy_only_when_one_is_configured(self):
        assert netproxy.aiohttp_session_kwargs("discord") == {}
        netproxy.install(
            NetworkConfig.from_dict(
                {"proxies": {"discord": {"url": "socks5://127.0.0.1:1"}}}
            )
        )
        kwargs = netproxy.aiohttp_session_kwargs("discord")
        assert kwargs["trust_env"] is False and "connector" in kwargs
        assert (
            netproxy.aiohttp_session_kwargs("gitlab") == {}
        )  # another service: direct
        await kwargs["connector"].close()

    async def test_telethon_client_is_built_with_the_telegram_proxy(self):
        from vulquantafs.backends.telegram.impl.telethon import _RPCOnlyTelegramClient
        from telethon.sessions import StringSession

        netproxy.install(
            NetworkConfig.from_dict(
                {"proxies": {"telegram": {"url": "socks5h://u:p@127.0.0.1:9"}}}
            )
        )
        client = _RPCOnlyTelegramClient(
            StringSession(), 1, "a" * 32, receive_updates=False
        )
        assert client._proxy == ("socks5", "127.0.0.1", 9, True, "u", "p")
        netproxy.install(NetworkConfig())
        client = _RPCOnlyTelegramClient(
            StringSession(), 1, "a" * 32, receive_updates=False
        )
        assert client._proxy is None

    async def test_a_lost_ping_does_not_reconnect_telegram_forever(self):
        """Telethon went on waiting for the ping of the old connection, and
        so reconnected once a minute for the rest of the run."""
        from telethon.sessions import StringSession

        from vulquantafs.backends.telegram.impl.telethon import _RPCOnlyTelegramClient

        client = _RPCOnlyTelegramClient(
            StringSession(), 1, "a" * 32, receive_updates=False
        )
        sender = client._sender
        setattr(sender, "send", lambda request: None)
        sender._keepalive_ping(1)
        assert sender._ping == 1
        sender._keepalive_ping(2)  # no pong: reconnects
        assert sender._ping is None
        sender._keepalive_ping(3)  # the new connection gets a ping of its own
        assert sender._ping == 3

    def test_github_requests_use_the_proxy_and_ignore_the_environment(self):
        from github import Github

        netproxy.install_github_proxy(ProxySpec.parse("socks5h://u:p@127.0.0.1:9"))
        gh = Github("token")
        cnx = gh._Github__requester._Requester__httpsConnectionClass("api.github.com", 443)  # type: ignore[attr-defined]
        assert cnx.session.proxies["https"] == "socks5h://u:p@127.0.0.1:9"
        assert cnx.session.trust_env is False
        netproxy.reset_github_proxy()
        cnx = gh._Github__requester._Requester__httpsConnectionClass("api.github.com", 443)  # type: ignore[attr-defined]
        assert not cnx.session.proxies


@pytest.mark.parametrize("kind", ["socks4", "socks5", "socks5h", "http"])
class TestProbe:
    async def test_tunnel_through_each_protocol(self, kind):
        server, port = await echo_server()
        fake_kind = "socks5" if kind == "socks5h" else kind
        async with FakeProxy(fake_kind) as proxy:
            spec = ProxySpec.build(kind, "127.0.0.1", proxy.port)
            await probe(spec, "127.0.0.1", port)
            assert proxy.requests == [("127.0.0.1", port)]
        server.close()

    async def test_wrong_credentials_are_refused(self, kind):
        if kind == "socks4":
            pytest.skip("SOCKS4 has no password")
        server, port = await echo_server()
        fake_kind = "socks5" if kind == "socks5h" else kind
        async with FakeProxy(fake_kind, auth=("user", "secret-pw")) as proxy:
            bad = ProxySpec.build(kind, "127.0.0.1", proxy.port, "user", "wrong")
            with pytest.raises(ProxyUnavailable) as exc:
                await probe(bad, "127.0.0.1", port)
            assert "secret-pw" not in str(exc.value) and "wrong" not in str(exc.value)
            assert proxy.auth_failures == 1
            good = ProxySpec.build(kind, "127.0.0.1", proxy.port, "user", "secret-pw")
            await probe(good, "127.0.0.1", port)
        server.close()

    async def test_unreachable_proxy(self, kind):
        with pytest.raises(ProxyUnavailable, match="not reachable"):
            await probe(
                ProxySpec.build(kind, "127.0.0.1", free_port()),
                "127.0.0.1",
                1,
                timeout=2,
            )


async def test_socks4_username_is_checked():
    server, port = await echo_server()
    async with FakeProxy("socks4", auth=("alice", "")) as proxy:
        with pytest.raises(ProxyUnavailable):
            await probe(
                ProxySpec.build("socks4", "127.0.0.1", proxy.port, "mallory"),
                "127.0.0.1",
                port,
            )
        await probe(
            ProxySpec.build("socks4", "127.0.0.1", proxy.port, "alice"),
            "127.0.0.1",
            port,
        )
    server.close()


class TestKillSwitch:
    def net(self, **svc):
        return NetworkConfig.from_dict({"proxies": svc})

    async def test_kill_switch_on_refuses_to_start_when_the_proxy_is_down(self):
        net = self.net(
            telegram={"url": f"socks5://127.0.0.1:{free_port()}", "kill_switch": True}
        )
        with pytest.raises(ProxyUnavailable, match="kill switch is on"):
            await verify_proxies(net, {"telegram": [("127.0.0.1", 1)]})
        assert "telegram" in net.proxies  # never silently dropped

    async def test_kill_switch_off_falls_back_to_direct_with_a_warning(self, caplog):
        net = self.net(telegram={"url": f"socks5://127.0.0.1:{free_port()}"})
        with caplog.at_level(logging.WARNING):
            await verify_proxies(net, {"telegram": [("127.0.0.1", 1)]})
        assert net.proxies == {}
        assert "connecting directly" in caplog.text

    async def test_the_switch_is_independent_per_service(self):
        server, port = await echo_server()
        async with FakeProxy("http") as up:
            net = self.net(
                telegram={
                    "url": f"socks5://127.0.0.1:{free_port()}",
                    "kill_switch": False,
                },
                discord={"url": f"http://127.0.0.1:{up.port}", "kill_switch": True},
                github={"url": f"http://127.0.0.1:{free_port()}", "kill_switch": True},
            )
            targets = {
                s: [("127.0.0.1", port)] for s in ("telegram", "discord", "github")
            }
            with pytest.raises(ProxyUnavailable, match="github"):
                await verify_proxies(net, targets)
            # telegram (switch off, down) was dropped, discord (up) kept
            assert set(net.proxies) == {"discord", "github"}
        server.close()

    async def test_one_unreachable_destination_does_not_veto_the_proxy(
        self, caplog, monkeypatch
    ):
        import vulquantafs.netproxy as mod

        async def probe(spec, host, port):
            if port == 2:
                raise ProxyUnavailable("cannot reach 127.0.0.1:2")

        monkeypatch.setattr(mod, "probe", probe)
        net = self.net(gitlab={"url": "http://127.0.0.1:3128", "kill_switch": True})
        with caplog.at_level(logging.WARNING):
            await verify_proxies(net, {"gitlab": [("127.0.0.1", 1), ("127.0.0.1", 2)]})
        assert "gitlab" in net.proxies  # kept, and the server starts
        assert "keeping the proxy" in caplog.text
        with pytest.raises(ProxyUnavailable, match="kill switch is on"):
            await verify_proxies(net, {"gitlab": [("127.0.0.1", 2)]})

    async def test_services_without_a_proxy_or_not_in_use_are_untouched(self):
        net = self.net(
            gitlab={"url": f"socks5://127.0.0.1:{free_port()}", "kill_switch": True}
        )
        await verify_proxies(net, {"telegram": [("127.0.0.1", 1)]})  # gitlab not used
        await verify_proxies(NetworkConfig(), {"telegram": [("127.0.0.1", 1)]})

    async def test_an_http_proxy_refusing_the_target_counts_as_unavailable(self):
        async with FakeProxy("http", auth=("u", "p")) as proxy:
            net = self.net(
                github={"url": f"http://127.0.0.1:{proxy.port}", "kill_switch": True}
            )
            with pytest.raises(ProxyUnavailable, match="status 407"):
                await verify_proxies(net, {"github": [("127.0.0.1", 1)]})


class TestTrafficReallyUsesTheProxy:
    """Real requests through real (fake) proxies; proving no direct path."""

    async def test_aiohttp_session_goes_through_socks5_and_http(self):
        import aiohttp
        from aiohttp import web

        async def hello(_):
            return web.Response(text="hello")

        runner = web.AppRunner(web.Application())
        runner.app.router.add_get("/", hello)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            for kind in ("socks5", "http"):
                async with FakeProxy(kind) as proxy:
                    netproxy.install(
                        NetworkConfig.from_dict(
                            {
                                "proxies": {
                                    "gitlab": {
                                        "url": f"{kind}://127.0.0.1:{proxy.port}"
                                    }
                                }
                            }
                        )
                    )
                    async with aiohttp.ClientSession(
                        **netproxy.aiohttp_session_kwargs("gitlab")
                    ) as s:
                        async with s.get(f"http://127.0.0.1:{port}/") as r:
                            assert await r.text() == "hello"
                    assert proxy.requests == [("127.0.0.1", port)]
        finally:
            await runner.cleanup()

    async def test_a_dead_proxy_fails_the_request_instead_of_going_direct(self):
        import aiohttp
        from aiohttp import web

        runner = web.AppRunner(web.Application())
        runner.app.router.add_get("/", lambda r: web.Response(text="direct!"))  # type: ignore[arg-type, return-value]
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            netproxy.install(
                NetworkConfig.from_dict(
                    {
                        "proxies": {
                            "gitlab": {
                                "url": f"socks5://127.0.0.1:{free_port()}",
                                "kill_switch": True,
                            }
                        }
                    }
                )
            )
            async with aiohttp.ClientSession(
                **netproxy.aiohttp_session_kwargs("gitlab")
            ) as s:
                with pytest.raises(netproxy.client_errors()):
                    async with s.get(f"http://127.0.0.1:{port}/"):
                        pytest.fail("the request must not bypass the proxy")
        finally:
            await runner.cleanup()

    async def test_requests_session_of_github_goes_through_the_proxy(self):
        server, port = await echo_server()
        async with FakeProxy("socks5") as proxy:
            netproxy.install_github_proxy(
                ProxySpec.parse(f"socks5h://127.0.0.1:{proxy.port}")
            )
            from github import Github

            gh = Github("t")
            cnx = gh._Github__requester._Requester__httpConnectionClass("127.0.0.1", port)  # type: ignore[attr-defined]
            await asyncio.to_thread(self._poke, cnx, port)
            assert proxy.requests == [("127.0.0.1", port)]
        server.close()

    @staticmethod
    def _poke(cnx, port):
        import requests

        try:
            cnx.session.get(f"http://127.0.0.1:{port}/", timeout=3)
        except requests.RequestException:
            pass  # the echo server is not HTTP; the tunnel itself is what counts


class TestFailuresStayFailures:
    def _repo(self, base_url):
        from vulquantafs.config import GitlabRepoConfig
        from vulquantafs.core.repository.impl.metadata.gitlab_repo import (
            GitlabRepoMetadataRepository,
        )

        cfg = GitlabRepoConfig.from_dict(
            {
                "repo": "g/p",
                "branch": "main",
                "access_token": "tok",
                "base_url": base_url,
                "requests_per_second": 100,
            }
        )
        return GitlabRepoMetadataRepository(cfg)

    async def test_gitlab_store_reports_a_dead_proxy_as_a_technical_error(self):
        from vulquantafs.errors import TechnicalError

        netproxy.install(
            NetworkConfig.from_dict(
                {
                    "proxies": {
                        "gitlab": {
                            "url": f"socks5://127.0.0.1:{free_port()}",
                            "kill_switch": True,
                        }
                    }
                }
            )
        )
        repo = self._repo("http://127.0.0.1:9")  # nothing listens there either
        try:
            with pytest.raises(TechnicalError, match="request failed"):
                await repo.get()
        finally:
            await repo.close()

    async def test_gitlab_store_reaches_gitlab_through_the_proxy(self):
        from aiohttp import web
        from vulquantafs.errors.vulquantafs import NoStoredMetadata

        async def no_document(request):
            # The project is there, the document in it is not.
            if "/repository/" in request.path:
                return web.Response(status=404)
            return web.json_response({"id": 1})

        runner = web.AppRunner(web.Application())
        runner.app.router.add_route("*", "/{tail:.*}", no_document)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        try:
            async with FakeProxy("socks5", auth=("u", "p")) as proxy:
                netproxy.install(
                    NetworkConfig.from_dict(
                        {
                            "proxies": {
                                "gitlab": {
                                    "url": f"socks5://u:p@127.0.0.1:{proxy.port}"
                                }
                            }
                        }
                    )
                )
                repo = self._repo(f"http://127.0.0.1:{port}")
                try:
                    # The server's 404 means the request arrived: "no document".
                    with pytest.raises(NoStoredMetadata):
                        await repo.get()
                finally:
                    await repo.close()
                assert proxy.requests and proxy.requests[0] == ("127.0.0.1", port)
        finally:
            await runner.cleanup()


def test_proxies_as_a_list_is_a_clean_config_error():
    with pytest.raises(ValueError, match="mapping"):
        NetworkConfig.from_dict({"proxies": ["telegram"]})


def test_overlong_credentials_are_a_config_error():
    with pytest.raises(ValueError, match="255"):
        NetworkConfig.from_dict(
            {"proxies": {"github": {"url": "socks5://" + "u" * 300 + ":p@h:1080"}}}
        )


def test_the_github_proxy_keeps_connection_reuse():
    from github.Requester import Requester

    from vulquantafs.netproxy import ProxySpec, install_github_proxy, reset_github_proxy

    try:
        install_github_proxy(ProxySpec.parse("http://127.0.0.1:3128"))
        assert Requester._Requester__persist is True  # type: ignore[attr-defined]
    finally:
        reset_github_proxy()


class TestContainerHint:
    async def test_a_loopback_proxy_in_a_container_explains_the_host_route(
        self, monkeypatch
    ):
        monkeypatch.setenv("VULQUANTAFS_IN_CONTAINER", "1")
        spec = ProxySpec.parse(f"socks5h://127.0.0.1:{free_port()}")
        with pytest.raises(ProxyUnavailable, match="host.docker.internal"):
            await probe(spec, "127.0.0.1", 1)

    async def test_no_hint_outside_a_container_or_for_other_hosts(self, monkeypatch):
        import vulquantafs.netproxy as mod

        monkeypatch.setattr(mod, "in_container", lambda: False)
        assert mod.container_hint("127.0.0.1") == ""
        monkeypatch.setattr(mod, "in_container", lambda: True)
        assert mod.container_hint("proxy.lan") == ""
        assert mod.container_hint("localhost") != ""
        assert mod.container_hint("::1") != ""


def test_an_explicit_port_zero_in_a_url_is_refused_like_the_structured_form():
    with pytest.raises(ValueError, match="port"):
        ProxySpec.parse("socks5://127.0.0.1:0")
    with pytest.raises(ValueError, match="port"):
        NetworkConfig.from_dict(
            {"proxies": {"github": {"protocol": "socks5", "host": "h", "port": 0}}}
        )
    assert ProxySpec.parse("http://proxy.lan").port == 8080
