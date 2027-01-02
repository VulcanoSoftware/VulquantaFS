import asyncio

import aiohttp
import pytest
import requests

from vulquantafs import faults
from vulquantafs.errors.base import RpcTimeoutError
from vulquantafs.outage import OutageStore


@pytest.fixture(autouse=True)
async def _stop_replays():
    yield
    tasks = list(faults._replayers.values())
    faults.reset()
    if tasks:
        await asyncio.wait(tasks, timeout=1)


@pytest.fixture
def store(tmp_path):
    s = OutageStore(str(tmp_path / "o.json"))
    faults.install(s.status_of)
    return s


def _set(store, service, status):
    version = [x for x in store.public()["services"] if x["service"] == service][0][
        "version"
    ]
    store.set_status(service, status, "admin", if_version=version)


async def test_operational_does_nothing(store):
    ran = []

    async def call():
        ran.append(1)
        return "ok"

    assert await faults.gated("telegram", "x", call()) == "ok"
    assert ran == [1]


@pytest.mark.parametrize("status", ["major_outage", "maintenance"])
async def test_failing_statuses_refuse_every_call_without_starting_it(store, status):
    _set(store, "telegram", status)
    started = []

    async def call():
        started.append(1)

    with pytest.raises(RpcTimeoutError, match="simulated outage"):
        await faults.gated("telegram", "send", call(), RpcTimeoutError)
    assert started == []
    # Other services are untouched.
    await faults.gate("discord", "x", aiohttp.ClientConnectionError)


async def test_degraded_delays(store, monkeypatch):
    monkeypatch.setattr(faults, "DEGRADED_DELAY_S", 0.2)
    _set(store, "gitlab", "degraded")
    loop = asyncio.get_running_loop()
    start = loop.time()
    await faults.gate("gitlab", "x")
    assert loop.time() - start >= 0.18


async def test_partial_outage_fails_some_calls(store, monkeypatch):
    monkeypatch.setattr(faults, "DEGRADED_DELAY_S", 0)
    _set(store, "discord", "partial_outage")
    failures = 0
    for _ in range(200):
        try:
            await faults.gate("discord", "x", aiohttp.ClientConnectionError)
        except aiohttp.ClientConnectionError:
            failures += 1
    assert 40 < failures < 160


async def test_restoring_operational_ends_it_at_once(store):
    _set(store, "github", "major_outage")
    with pytest.raises(requests.exceptions.ConnectionError):
        faults.gate_sync("github", "x", requests.exceptions.ConnectionError)
    _set(store, "github", "operational")
    faults.gate_sync("github", "x", requests.exceptions.ConnectionError)


async def test_off_means_announcements_only(store):
    _set(store, "telegram", "major_outage")
    faults.install(None)
    await faults.gate("telegram", "x", RpcTimeoutError)


async def test_telegram_client_calls_fail_during_a_simulated_outage(store):
    from vulquantafs.backends.telegram.interface import ITDLibClient

    class Client(ITDLibClient):
        pass

    for name in list(getattr(ITDLibClient, "__abstractmethods__", [])):
        setattr(Client, name, lambda self, *a, **k: None)
    Client.__abstractmethods__ = frozenset()
    client = Client()  # type: ignore[abstract]
    _set(store, "telegram", "major_outage")

    async def rpc():
        return 1

    with pytest.raises(RpcTimeoutError):
        await client._bounded("get_messages", rpc())


async def test_github_requests_fail_during_a_simulated_outage(store):
    from github.Requester import Requester

    from vulquantafs import netproxy

    try:
        netproxy.install_github_proxy(None)
        https_class = Requester._Requester__httpsConnectionClass  # type: ignore[attr-defined]
        conn = https_class("api.github.com", 443)
        _set(store, "github", "major_outage")
        with pytest.raises(requests.exceptions.ConnectionError, match="simulated"):
            conn.request("GET", "/user", None, {})
    finally:
        netproxy.reset_github_proxy()


def test_the_store_keeps_its_isolation_from_backend_code():
    import ast
    import inspect

    import vulquantafs.outage as mod

    names: set = set()
    for n in ast.walk(ast.parse(inspect.getsource(mod))):
        if isinstance(n, ast.ImportFrom):
            names.add(n.module)
        elif isinstance(n, ast.Import):
            names.update(a.name for a in n.names)
    assert not any(str(x).startswith("vulquantafs.backends") for x in names)


async def test_a_simulated_refusal_keeps_the_telethon_sender(store):
    from vulquantafs.backends.telegram.impl import telethon as impl

    client = object.__new__(impl.TelethonAPI)
    dropped: list = []
    client._drop_silent_sender = dropped.append  # type: ignore[method-assign,assignment]
    _set(store, "telegram", "major_outage")

    async def action():
        raise AssertionError("must not start")

    with pytest.raises(RpcTimeoutError):
        await client._connected_rpc("get_messages", object(), action)  # type: ignore[arg-type]
    assert dropped == []


async def test_bounded_part_leaves_the_outage_to_the_client_call(store, monkeypatch):
    from vulquantafs.backends.telegram import interface

    decisions = []
    monkeypatch.setattr(interface.faults, "gate", lambda *a, **k: decisions.append(a))
    _set(store, "telegram", "major_outage")

    async def rpc():
        return 1

    assert await interface.bounded_part("part 1", rpc()) == 1
    assert decisions == []


async def test_every_discord_rest_request_meets_the_outage(store):
    import discord

    from vulquantafs.backends.discord import client as mod

    bot = discord.Client(intents=discord.Intents.default())
    sent = []

    async def request(route, **kwargs):
        sent.append(route)

    bot.http.request = request  # type: ignore[method-assign]
    mod._gate_requests(bot)
    await bot.http.request("first")
    _set(store, "discord", "major_outage")
    with pytest.raises(aiohttp.ClientConnectionError, match="simulated"):
        await bot.http.request("second")
    assert sent == ["first"]


async def test_a_simulated_delay_counts_against_the_telethon_deadline(
    store, monkeypatch
):
    from vulquantafs.backends.telegram.impl import telethon as impl
    from vulquantafs.config import get_config

    monkeypatch.setattr(faults, "DEGRADED_DELAY_S", 0.5)
    monkeypatch.setattr(get_config().vulquantafs.transfer, "rpc_timeout_s", 0.1)
    client = object.__new__(impl.TelethonAPI)
    dropped: list = []
    client._drop_silent_sender = dropped.append  # type: ignore[method-assign,assignment]
    _set(store, "telegram", "degraded")

    async def action():
        return 1

    with pytest.raises(RpcTimeoutError):
        await client._connected_rpc("get_messages", object(), action)  # type: ignore[arg-type]
    assert dropped == []


async def test_a_deadline_while_waiting_for_a_reconnect_keeps_the_sender(
    store, monkeypatch
):
    import collections

    from vulquantafs.backends.telegram.impl import telethon as impl
    from vulquantafs.config import get_config

    monkeypatch.setattr(get_config().vulquantafs.transfer, "rpc_timeout_s", 0.1)
    client = object.__new__(impl.TelethonAPI)
    dropped: list = []
    client._drop_silent_sender = dropped.append  # type: ignore[method-assign,assignment]
    client._reconnect_locks = collections.defaultdict(asyncio.Lock)  # type: ignore[assignment]

    class Sender:
        def is_connected(self):
            return False

    sender = Sender()
    lock = client._reconnect_locks[id(sender)]
    await lock.acquire()  # another caller is reconnecting
    try:

        async def action():
            return 1

        with pytest.raises(RpcTimeoutError):
            await client._connected_rpc("get_messages", sender, action)  # type: ignore[arg-type]
    finally:
        lock.release()
    assert dropped == []


async def test_a_refused_deletion_fails_and_runs_once_operational(store, monkeypatch):
    monkeypatch.setattr(faults, "REPLAY_INTERVAL_S", 0.01)
    _set(store, "telegram", "major_outage")
    deleted = []

    async def delete():
        deleted.append(1)

    with pytest.raises(RpcTimeoutError, match="simulated"):
        await faults.gate_deletion("telegram", "delete", delete, RpcTimeoutError)
    await asyncio.sleep(0.05)
    assert deleted == [] and faults.deferred_count() == 1
    _set(store, "telegram", "operational")
    for _ in range(100):
        if deleted:
            break
        await asyncio.sleep(0.01)
    assert deleted == [1] and faults.deferred_count() == 0


async def test_kept_deletions_run_at_shutdown_despite_the_outage(store):
    _set(store, "discord", "maintenance")
    deleted = []

    async def delete():
        deleted.append(1)

    with pytest.raises(aiohttp.ClientConnectionError):
        await faults.gate_deletion(
            "discord", "delete", delete, aiohttp.ClientConnectionError
        )
    await faults.run_deferred(1.0)
    assert deleted == [1] and faults.deferred_count() == 0


async def test_a_discord_deletion_meets_the_outage_once(store):
    import discord

    from vulquantafs.backends.discord import client as mod

    class Route:
        def __init__(self, method, path):
            self.method, self.path = method, path

    bot = discord.Client(intents=discord.Intents.default())
    sent = []

    async def request(route, **kwargs):
        sent.append(route.path)

    bot.http.request = request  # type: ignore[method-assign]
    mod._gate_requests(bot)
    api = mod.DiscordBotAPI(bot)

    async def delete(channel_id, message_ids):
        # The lookup and the deletion requests inside are not gated again.
        await bot.http.request(Route("GET", f"/channels/{channel_id}"))  # type: ignore[arg-type]
        await bot.http.request(Route("DELETE", f"/channels/{channel_id}/messages/2"))  # type: ignore[arg-type]
        return []

    api._delete = delete  # type: ignore[method-assign]
    await api.delete_messages(1, [2])
    assert len(sent) == 2
    _set(store, "discord", "major_outage")
    with pytest.raises(aiohttp.ClientConnectionError, match="simulated"):
        await api.delete_messages(1, [2])
    assert len(sent) == 2 and faults.deferred_count() == 1
    with pytest.raises(aiohttp.ClientConnectionError):
        await bot.http.request(Route("DELETE", "/channels/1/messages/3"))  # type: ignore[arg-type]


async def test_a_drop_for_a_replaced_connection_leaves_the_new_one(store):
    from vulquantafs.backends.telegram.impl import telethon as impl

    client = object.__new__(impl.TelethonAPI)
    client._reconnect_locks = {}  # type: ignore[assignment]
    client._generations = {}
    client._drops = set()

    class Sender:
        disconnected = False

        def is_connected(self):
            return True

        async def disconnect(self):
            self.disconnected = True

    sender = Sender()
    client._reconnect_locks[id(sender)] = asyncio.Lock()
    client._generations[id(sender)] = 2  # reconnected since generation 1
    client._drop_silent_sender(sender, 1)  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    assert not sender.disconnected
    client._drop_silent_sender(sender, 2)  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    assert sender.disconnected


async def _refuse(service, delete, error=RpcTimeoutError):
    with pytest.raises(error):
        await faults.gate_deletion(service, "delete", delete, error)


async def test_an_interrupted_replay_keeps_what_it_did_not_finish(store, monkeypatch):
    monkeypatch.setattr(faults, "REPLAY_INTERVAL_S", 0.01)
    _set(store, "telegram", "major_outage")
    started, done = [], []
    release = asyncio.Event()

    async def slow():
        started.append("slow")
        await release.wait()
        done.append("slow")

    async def quick():
        done.append("quick")

    await _refuse("telegram", slow)
    await _refuse("telegram", quick)
    _set(store, "telegram", "operational")
    for _ in range(100):
        if started:
            break
        await asyncio.sleep(0.01)
    assert started == ["slow"]
    # Shutdown interrupts the replay mid-call: nothing is lost.
    release.set()
    await faults.run_deferred(1.0)
    assert "quick" in done and faults.deferred_count() == 0


async def test_a_stalled_deletion_does_not_hold_up_another_service(store, monkeypatch):
    monkeypatch.setattr(faults, "REPLAY_INTERVAL_S", 0.01)
    _set(store, "telegram", "major_outage")
    _set(store, "discord", "major_outage")
    done = []

    async def stall():
        await asyncio.Event().wait()

    async def discord_delete():
        done.append("discord")

    await _refuse("telegram", stall)
    await _refuse("discord", discord_delete, aiohttp.ClientConnectionError)
    _set(store, "telegram", "operational")
    _set(store, "discord", "operational")
    for _ in range(100):
        if done:
            break
        await asyncio.sleep(0.01)
    assert done == ["discord"]
    assert faults.deferred_count() == 1  # the stalled one is still kept


async def test_an_outage_declared_mid_replay_stops_the_rest(store, monkeypatch):
    monkeypatch.setattr(faults, "REPLAY_INTERVAL_S", 0.01)
    _set(store, "telegram", "major_outage")
    done = []

    async def first():
        done.append("first")
        _set(store, "telegram", "major_outage")

    async def second():
        done.append("second")

    await _refuse("telegram", first)
    await _refuse("telegram", second)
    _set(store, "telegram", "operational")
    for _ in range(100):
        if done:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert done == ["first"] and faults.deferred_count() == 1


async def test_a_replay_attempt_that_times_out_is_kept(store, monkeypatch):
    monkeypatch.setattr(faults, "REPLAY_ATTEMPT_TIMEOUT_S", 0.05)
    _set(store, "telegram", "major_outage")

    async def stall():
        await asyncio.Event().wait()

    await _refuse("telegram", stall)
    await faults._drain("telegram", check_status=False, attempt_timeout=None)
    assert faults.deferred_count() == 1


async def test_a_refused_discord_deletion_keeps_every_later_request(store):
    import discord

    from vulquantafs.backends.discord import client as mod

    bot = discord.Client(intents=discord.Intents.default())
    api = mod.DiscordBotAPI(bot)
    deleted: list = []

    async def delete(channel_id, unit):
        deleted.append(list(unit))
        return []

    api._delete = delete  # type: ignore[method-assign]
    _set(store, "discord", "major_outage")
    # Small ids are old messages: one request each.
    with pytest.raises(aiohttp.ClientConnectionError):
        await api.delete_messages(1, [2, 3, 4])
    assert deleted == [] and faults.deferred_count() == 3
    await faults.run_deferred(1.0)
    assert deleted == [[2], [3], [4]] and faults.deferred_count() == 0


async def test_a_kept_bulk_deletion_that_aged_is_split_and_kept_per_message(store):
    """A bulk request that Discord refuses when it finally runs (messages by
    now too old, or some gone) becomes single requests, each meeting the
    outage on its own and kept on its own."""
    import discord

    from vulquantafs.backends.discord import client as mod

    bot = discord.Client(intents=discord.Intents.default())
    api = mod.DiscordBotAPI(bot)
    singles: list = []

    async def run_unit(channel_id, unit):
        if len(unit) > 1:
            # The bulk request turns out unusable: split, and Discord goes
            # down again before the singles.
            _set(store, "discord", "major_outage")
            return [[mid] for mid in unit]
        singles.append(unit[0])
        return []

    api._run_unit = run_unit  # type: ignore[method-assign]
    with pytest.raises(aiohttp.ClientConnectionError):
        await api._delete_units(1, [[10, 11, 12]])
    assert singles == [] and faults.deferred_count() == 3
    _set(store, "discord", "operational")
    await faults.run_deferred(1.0)
    assert singles == [10, 11, 12] and faults.deferred_count() == 0


async def test_follow_ups_of_a_kept_deletion_run_at_shutdown_despite_the_outage(
    store,
):
    import discord

    from vulquantafs.backends.discord import client as mod

    bot = discord.Client(intents=discord.Intents.default())
    api = mod.DiscordBotAPI(bot)
    singles: list = []

    async def run_unit(channel_id, unit):
        if len(unit) > 1:
            return [[mid] for mid in unit]
        singles.append(unit[0])
        return []

    api._run_unit = run_unit  # type: ignore[method-assign]
    _set(store, "discord", "major_outage")
    with pytest.raises(aiohttp.ClientConnectionError):
        await api._delete_units(1, [[10, 11]])
    await faults.run_deferred(1.0)
    assert singles == [10, 11] and faults.deferred_count() == 0


async def test_a_kept_split_keeps_its_progress_and_survives_a_failure(store):
    import discord

    from vulquantafs.backends.discord import client as mod

    bot = discord.Client(intents=discord.Intents.default())
    api = mod.DiscordBotAPI(bot)
    singles: list = []

    async def run_unit(channel_id, unit):
        if len(unit) > 1:
            return [[mid] for mid in unit]
        if unit[0] == 11:
            raise RuntimeError("a real provider error")
        singles.append(unit[0])
        return []

    api._run_unit = run_unit  # type: ignore[method-assign]
    _set(store, "discord", "major_outage")
    with pytest.raises(aiohttp.ClientConnectionError):
        await api._delete_units(1, [[10, 11, 12]])
    assert faults.deferred_count() == 1
    await faults.run_deferred(1.0)
    # 11 failed for real (as a real failed delete); 12 was still carried out.
    assert singles == [10, 12] and faults.deferred_count() == 0


async def test_a_kept_deletion_is_not_retried_by_the_discord_store(store):
    from vulquantafs.backends.discord.client import is_transient

    _set(store, "discord", "major_outage")

    async def delete():
        return None

    with pytest.raises(aiohttp.ClientConnectionError) as refused:
        await faults.gate_deletion(
            "discord", "delete", delete, aiohttp.ClientConnectionError
        )
    assert not is_transient(refused.value)


async def test_an_outage_declared_during_a_lookup_stops_and_keeps_the_request(store):
    import discord

    from vulquantafs.backends.discord import client as mod

    bot = discord.Client(intents=discord.Intents.default())
    api = mod.DiscordBotAPI(bot)
    deleted: list = []

    class Channel:
        def get_partial_message(self, mid):
            class Message:
                async def delete(self):
                    deleted.append(mid)

            return Message()

    async def lookup(channel_id):
        # Discord goes down while the channel is being looked up.
        _set(store, "discord", "major_outage")
        return Channel()

    api._channel = lookup  # type: ignore[method-assign]
    with pytest.raises(aiohttp.ClientConnectionError):
        await api.delete_messages(1, [2, 3])
    assert deleted == [] and faults.deferred_count() == 2
    await faults.run_deferred(1.0)
    assert sorted(deleted) == [2, 3] and faults.deferred_count() == 0


async def test_a_replayed_deletion_that_fails_is_tried_again(store, monkeypatch):
    monkeypatch.setattr(faults, "REPLAY_INTERVAL_S", 0.01)
    _set(store, "telegram", "major_outage")
    calls: list = []

    async def flaky():
        calls.append(1)
        if len(calls) < 2:
            raise RuntimeError("rate limited")

    await _refuse("telegram", flaky)
    _set(store, "telegram", "operational")
    for _ in range(200):
        if faults.deferred_count() == 0:
            break
        await asyncio.sleep(0.01)
    assert len(calls) == 2 and faults.deferred_count() == 0


async def test_a_deletion_refused_again_keeps_its_place_in_line(store, monkeypatch):
    monkeypatch.setattr(faults, "REPLAY_INTERVAL_S", 0.01)
    _set(store, "telegram", "major_outage")
    order: list = []

    async def first():
        order.append("first")
        # An outage declared while it runs: refused and kept anew.
        _set(store, "telegram", "major_outage")
        faults.keep("telegram", "first", first_again)
        refused = RpcTimeoutError("simulated")
        setattr(refused, "deletion_kept", True)
        raise refused

    async def first_again():
        order.append("first again")

    async def second():
        order.append("second")

    await _refuse("telegram", first)
    await _refuse("telegram", second)
    _set(store, "telegram", "operational")
    for _ in range(100):
        if order:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert order == ["first"]
    await faults.run_deferred(1.0)
    assert order == ["first", "first again", "second"]


async def test_a_slow_deletion_moves_behind_the_others(store, monkeypatch):
    monkeypatch.setattr(faults, "REPLAY_ATTEMPT_TIMEOUT_S", 0.05)
    _set(store, "telegram", "major_outage")
    done: list = []

    async def stall():
        await asyncio.Event().wait()

    async def quick():
        done.append("quick")

    await _refuse("telegram", stall)
    await _refuse("telegram", quick)
    # First pass: the stalled one times out and goes to the back.
    await faults._drain("telegram", check_status=False, attempt_timeout=None)
    # Second pass: the quick one runs although the slow one is still kept.
    await faults._drain("telegram", check_status=False, attempt_timeout=None)
    assert done == ["quick"]
    # Slow is not failed: however often it times out, it stays kept.
    for _ in range(faults.REPLAY_MAX_ATTEMPTS + 2):
        await faults._drain("telegram", check_status=False, attempt_timeout=None)
    assert faults.deferred_count() == 1


async def test_a_provider_timeout_counts_as_a_failure(store, monkeypatch):
    # A TimeoutError the provider raises itself (aiohttp's connection
    # timeout is one) is a failed delete, not a slow one: it uses up the
    # attempts instead of being retried for ever.
    monkeypatch.setattr(faults, "REPLAY_ATTEMPT_TIMEOUT_S", 5.0)
    _set(store, "telegram", "major_outage")
    calls: list = []

    async def times_out():
        calls.append(1)
        raise TimeoutError("connection timeout")

    await _refuse("telegram", times_out)
    for _ in range(faults.REPLAY_MAX_ATTEMPTS + 2):
        await faults._drain("telegram", check_status=False, attempt_timeout=None)
    assert len(calls) == faults.REPLAY_MAX_ATTEMPTS
    assert faults.deferred_count() == 0
