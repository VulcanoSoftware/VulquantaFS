"""Tests for turning a configured proxy into each library's own form.

The helpers exist so that no call to a proxied platform can silently fall
back to a direct connection; every test here therefore checks the
translation, not a live tunnel.
"""

import socket
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from vulquantafs.config import ProxyConfig
from vulquantafs.utils import proxy as proxy_utils


def make_proxy(url: str) -> ProxyConfig:
    return ProxyConfig(url)


@pytest.mark.parametrize(
    "url, scheme, host, port, username, password, remote_dns",
    [
        (
            "socks5://proxy.example:1080",
            "socks5",
            "proxy.example",
            1080,
            None,
            None,
            False,
        ),
        (
            "socks5h://proxy.example:1080",
            "socks5h",
            "proxy.example",
            1080,
            None,
            None,
            True,
        ),
        ("socks4://10.0.0.5:9050", "socks4", "10.0.0.5", 9050, None, None, False),
        ("http://proxy.example:8080", "http", "proxy.example", 8080, None, None, False),
        (
            "https://proxy.example:8443",
            "https",
            "proxy.example",
            8443,
            None,
            None,
            False,
        ),
        (
            "socks5://alice:s3cret@proxy.example:1080",
            "socks5",
            "proxy.example",
            1080,
            "alice",
            "s3cret",
            False,
        ),
    ],
)
def test_proxy_config_exposes_its_parts(
    url: str,
    scheme: str,
    host: str,
    port: int,
    username: Optional[str],
    password: Optional[str],
    remote_dns: bool,
) -> None:
    proxy = make_proxy(url)

    assert proxy.scheme == scheme
    assert proxy.host == host
    assert proxy.port == port
    assert proxy.username == username
    assert proxy.password == password
    assert proxy.remote_dns is remote_dns


def test_proxy_config_unquotes_percent_encoded_credentials() -> None:
    proxy = make_proxy("socks5://al%40ice:p%3Ass%2Fword@proxy.example:1080")

    assert proxy.username == "al@ice"
    assert proxy.password == "p:ss/word"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("ftp://proxy.example:21", "unsupported scheme"),
        ("socks5://proxy.example", "missing the proxy port"),
        ("socks5://:1080", "missing the proxy host"),
        ("socks5://proxy.example:99999", "not valid"),
        ("socks5://proxy.example:notaport", "not valid"),
    ],
)
def test_proxy_config_rejects_a_url_it_cannot_use(url: str, expected: str) -> None:
    with pytest.raises(ValueError, match=expected):
        ProxyConfig(url)


def test_proxy_config_from_dict_accepts_a_url_a_mapping_and_nothing() -> None:
    from_url = ProxyConfig.from_dict("socks5://proxy.example:1080")
    from_mapping = ProxyConfig.from_dict({"url": "socks5://proxy.example:1080"})

    assert from_url is not None
    assert from_mapping is not None
    assert from_url == from_mapping
    assert ProxyConfig.from_dict(None) is None
    assert ProxyConfig.from_dict("") is None
    assert ProxyConfig.from_dict("   ") is None
    assert ProxyConfig.from_dict({}) is None


def test_display_masks_the_password_but_keeps_the_user() -> None:
    proxy = make_proxy("socks5://alice:s3cret@proxy.example:1080")

    shown = proxy.display()

    assert "s3cret" not in shown
    assert shown == "socks5://alice:***@proxy.example:1080"


def test_display_keeps_a_bare_user() -> None:
    assert make_proxy("socks5://alice@proxy.example:1080").display() == (
        "socks5://alice@proxy.example:1080"
    )


def test_telethon_proxy_builds_the_tuple_it_takes() -> None:
    assert proxy_utils.telethon_proxy(None) is None

    proxy = make_proxy("socks5://alice:s3cret@proxy.example:1080")
    assert proxy_utils.telethon_proxy(proxy) == (
        "socks5",
        "proxy.example",
        1080,
        False,
        "alice",
        "s3cret",
    )


def test_telethon_proxy_degrades_socks5h_to_socks5_with_remote_dns() -> None:
    proxy = make_proxy("socks5h://proxy.example:1080")

    args = proxy_utils.telethon_proxy(proxy)
    assert args is not None
    scheme, host, port, rdns, username, password = args

    assert (scheme, host, port, rdns, username, password) == (
        "socks5",
        "proxy.example",
        1080,
        True,
        None,
        None,
    )


def test_telethon_proxy_keeps_an_http_proxy_scheme() -> None:
    proxy = make_proxy("http://proxy.example:8080")

    args = proxy_utils.telethon_proxy(proxy)
    assert args is not None
    assert args[0] == "http"


def test_pyrogram_proxy_builds_the_dict_it_takes() -> None:
    assert proxy_utils.pyrogram_proxy(None) is None

    proxy = make_proxy("socks5://alice:s3cret@proxy.example:1080")
    assert proxy_utils.pyrogram_proxy(proxy) == {
        "scheme": "socks5",
        "hostname": "proxy.example",
        "port": 1080,
        "username": "alice",
        "password": "s3cret",
    }


def test_pyrogram_proxy_degrades_socks5h_to_socks5() -> None:
    proxy = make_proxy("socks5h://proxy.example:1080")

    args = proxy_utils.pyrogram_proxy(proxy)
    assert args is not None
    assert args["scheme"] == "socks5"


def test_aiohttp_connector_is_none_without_a_socks_proxy() -> None:
    assert proxy_utils.aiohttp_connector(None) is None
    assert (
        proxy_utils.aiohttp_connector(make_proxy("http://proxy.example:8080")) is None
    )
    assert (
        proxy_utils.aiohttp_connector(make_proxy("https://proxy.example:8443")) is None
    )


@pytest.mark.asyncio
async def test_aiohttp_connector_tunnels_socks_and_enables_remote_dns() -> None:
    from aiohttp_socks import ProxyConnector

    direct = proxy_utils.aiohttp_connector(make_proxy("socks5://proxy.example:1080"))
    remote = proxy_utils.aiohttp_connector(make_proxy("socks5h://proxy.example:1080"))
    assert isinstance(direct, ProxyConnector)
    assert isinstance(remote, ProxyConnector)
    try:
        # The url aiohttp-socks gets for socks5h is the plain socks5 one:
        # the remote resolution is requested through rdns instead.
        assert remote._proxy_host == "proxy.example"
        assert remote._rdns is True
        assert direct._rdns is False
    finally:
        await direct.close()
        await remote.close()


def test_aiohttp_request_proxy_is_only_set_for_http_schemes() -> None:
    assert proxy_utils.aiohttp_request_proxy(None) is None
    assert (
        proxy_utils.aiohttp_request_proxy(make_proxy("socks5://proxy.example:1080"))
        is None
    )
    assert (
        proxy_utils.aiohttp_request_proxy(make_proxy("http://proxy.example:8080"))
        == "http://proxy.example:8080"
    )
    assert (
        proxy_utils.aiohttp_request_proxy(make_proxy("https://proxy.example:8443"))
        == "https://proxy.example:8443"
    )


def test_discord_proxy_kwargs_are_empty_without_a_proxy() -> None:
    assert proxy_utils.discord_proxy_kwargs(None) == {}


def test_discord_proxy_kwargs_use_the_built_in_option_for_http() -> None:
    kwargs = proxy_utils.discord_proxy_kwargs(make_proxy("http://proxy.example:8080"))

    assert kwargs == {"proxy": "http://proxy.example:8080"}


@pytest.mark.asyncio
async def test_discord_proxy_kwargs_use_a_connector_for_socks() -> None:
    from aiohttp_socks import ProxyConnector

    kwargs = proxy_utils.discord_proxy_kwargs(
        make_proxy("socks5h://proxy.example:1080")
    )

    assert set(kwargs) == {"connector"}
    assert isinstance(kwargs["connector"], ProxyConnector)
    await kwargs["connector"].close()


def test_requests_session_carries_the_proxy_for_both_schemes() -> None:
    plain = proxy_utils.requests_session(None)
    assert plain.proxies == {}

    proxied = proxy_utils.requests_session(make_proxy("http://proxy.example:8080"))
    try:
        assert proxied.proxies == {
            "http": "http://proxy.example:8080",
            "https": "http://proxy.example:8080",
        }
    finally:
        proxied.close()


def test_urllib3_proxy_manager_picks_the_manager_per_scheme() -> None:
    import urllib3
    from urllib3.contrib.socks import SOCKSProxyManager

    assert proxy_utils.urllib3_proxy_manager(None) is None
    assert isinstance(
        proxy_utils.urllib3_proxy_manager(make_proxy("socks5://proxy.example:1080")),
        SOCKSProxyManager,
    )
    assert isinstance(
        proxy_utils.urllib3_proxy_manager(make_proxy("http://proxy.example:8080")),
        urllib3.ProxyManager,
    )


def test_apply_github_proxy_leaves_a_client_without_proxy_alone() -> None:
    client = MagicMock()

    assert proxy_utils.apply_github_proxy(client, None) is client
    assert not client._Github__requester._Requester__connectionClass.called


def test_apply_github_proxy_swaps_the_connection_class_of_that_requester() -> None:
    from github.Requester import HTTPSRequestsConnectionClass

    requester = MagicMock()
    requester._Requester__scheme = "https"
    client = MagicMock()
    client._Github__requester = requester

    returned = proxy_utils.apply_github_proxy(
        client, make_proxy("http://proxy.example:8080")
    )

    assert returned is client
    connection_class = requester._Requester__connectionClass
    assert issubclass(connection_class, HTTPSRequestsConnectionClass)
    assert connection_class is not HTTPSRequestsConnectionClass
    assert connection_class.__name__ == "ProxiedHTTPSRequestsConnectionClass"


def test_apply_github_proxy_keeps_a_plain_http_requester_on_http() -> None:
    from github.Requester import HTTPRequestsConnectionClass

    requester = MagicMock()
    requester._Requester__scheme = "http"
    client = MagicMock()
    client._Github__requester = requester

    proxy_utils.apply_github_proxy(client, make_proxy("socks5://proxy.example:1080"))

    assert issubclass(
        requester._Requester__connectionClass, HTTPRequestsConnectionClass
    )


@pytest.mark.asyncio
async def test_verify_proxy_passes_when_the_proxy_accepts_a_connection() -> None:
    writer = MagicMock()
    writer.wait_closed = AsyncMock()
    with patch(
        "vulquantafs.utils.proxy.asyncio.open_connection",
        new=AsyncMock(return_value=(MagicMock(), writer)),
    ) as open_connection:
        await proxy_utils.verify_proxy(make_proxy("socks5://proxy.example:1080"))

    open_connection.assert_awaited_once_with("proxy.example", 1080)
    writer.close.assert_called_once()


@pytest.mark.asyncio
async def test_verify_proxy_reports_a_refused_connection() -> None:
    with patch(
        "vulquantafs.utils.proxy.asyncio.open_connection",
        new=AsyncMock(side_effect=ConnectionRefusedError("refused")),
    ):
        with pytest.raises(ConnectionError, match="unreachable"):
            await proxy_utils.verify_proxy(make_proxy("socks5://proxy.example:1080"))


@pytest.mark.asyncio
async def test_verify_proxy_names_the_container_trap_for_loopback() -> None:
    with patch(
        "vulquantafs.utils.proxy.asyncio.open_connection",
        new=AsyncMock(side_effect=ConnectionRefusedError("refused")),
    ):
        with pytest.raises(ConnectionError) as raised:
            await proxy_utils.verify_proxy(make_proxy("socks5://127.0.0.1:1080"))

    message = str(raised.value)
    assert "the container itself" in message
    assert "host.docker.internal" in message


@pytest.mark.asyncio
async def test_verify_proxy_names_the_missing_host_gateway_mapping() -> None:
    error = socket.gaierror(-2, "Name or service not known")
    with patch(
        "vulquantafs.utils.proxy.asyncio.open_connection",
        new=AsyncMock(side_effect=error),
    ):
        with pytest.raises(ConnectionError) as raised:
            await proxy_utils.verify_proxy(
                make_proxy("socks5://host.docker.internal:1080")
            )

    assert "--add-host=host.docker.internal:host-gateway" in str(raised.value)


@pytest.mark.asyncio
async def test_verify_proxy_reports_a_timeout() -> None:
    with (
        patch("vulquantafs.utils.proxy.VERIFY_TIMEOUT_SECONDS", 0.01),
        patch(
            "vulquantafs.utils.proxy.asyncio.open_connection",
            new=AsyncMock(side_effect=TimeoutError()),
        ),
    ):
        with pytest.raises(ConnectionError, match="unreachable"):
            await proxy_utils.verify_proxy(make_proxy("socks5://proxy.example:1080"))


class TestTransientProxyFailures:
    """A tunnel that cannot reach the target right now is not a config error.

    Both socks libraries turn a SOCKS5 reply into a ``ProxyError`` that is
    not an ``OSError``, so the retry loops keyed on ``ConnectionError`` and
    ``TimeoutError`` gave up on the boot the moment a WARP exit node
    answered "Host unreachable".
    """

    def test_an_unreachable_target_is_transient(self):
        from aiohttp_socks import ProxyError as AiohttpProxyError
        from python_socks._errors import ProxyError as SocksProxyError

        for error in (
            AiohttpProxyError("Host unreachable", error_code=0x04),
            SocksProxyError("Network unreachable", error_code=0x03),
            SocksProxyError("Connection refused", error_code=0x05),
            SocksProxyError("TTL expired", error_code=0x06),
            SocksProxyError("General SOCKS server failure", error_code=0x01),
        ):
            assert proxy_utils.is_transient_proxy_failure(error), error

    def test_a_reply_the_proxy_rules_out_is_permanent(self):
        from python_socks._errors import ProxyError as SocksProxyError

        for error in (
            SocksProxyError("Connection not allowed by ruleset", error_code=0x02),
            SocksProxyError("Command not supported", error_code=0x07),
            SocksProxyError("Address type not supported", error_code=0x08),
        ):
            assert not proxy_utils.is_transient_proxy_failure(error), error

    def test_a_reply_without_a_code_is_given_the_benefit_of_the_doubt(self):
        from python_socks._errors import ProxyError as SocksProxyError

        assert proxy_utils.is_transient_proxy_failure(SocksProxyError("odd reply"))

    def test_the_errors_the_callers_already_retry_are_not_this_helper_s_job(self):
        from python_socks._errors import ProxyConnectionError, ProxyTimeoutError

        # OSError and TimeoutError: every retry loop already takes them.
        assert isinstance(ProxyConnectionError("refused"), OSError)
        assert isinstance(ProxyTimeoutError("slow"), TimeoutError)
        assert not proxy_utils.is_transient_proxy_failure(ProxyConnectionError("x"))

    def test_an_unrelated_failure_is_not_a_proxy_failure(self):
        assert not proxy_utils.is_transient_proxy_failure(ValueError("nope"))
