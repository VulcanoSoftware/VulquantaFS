import asyncio
import logging
import signal
import sys
import time
from typing import Any, Dict

import pytest

import main as main_module
from main import (
    GRACEFUL_SHUTDOWN_SECONDS,
    LoggedServer,
    check_kill_switch,
    create_clients,
    create_store_factory,
    main,
    run,
    run_server,
    start_replication_workers,
)
from vulquantafs.config import Config
from vulquantafs.core.replication import ReplicationQueue
from vulquantafs.errors import TechnicalError

CONFIG: Dict[str, Any] = {
    "backends": {
        "telegram": {
            "api_id": 12345,
            "api_hash": "hash123",
            "bot": {"token": "bot_token", "session_file": "bot.session"},
        }
    },
    "stores": {
        "tg-main": {"backend": "telegram", "channel": "-1001"},
        "tg-spare": {"backend": "telegram", "channel": "-1002"},
    },
    "filesystems": {
        "media": {"primary": "tg-main", "mirrors": ["tg-spare"]},
        "notes": {"primary": "tg-spare", "allow_shared_store": True},
    },
    "vulquantafs": {
        "users": {},
        "jwt": {"secret": "jwt_secret", "algorithm": "HS256", "life": 3600},
        "server": {"host": "0.0.0.0", "port": 8080},
    },
}


@pytest.mark.parametrize("selection", [None, "asyncio", "uvloop"])
def test_run_selects_the_event_loop_and_closes_it(selection, monkeypatch, mocker):
    if selection is None:
        monkeypatch.delenv("VULQUANTAFS_EVENT_LOOP", raising=False)
    else:
        monkeypatch.setenv("VULQUANTAFS_EVENT_LOOP", selection)
    if selection == "uvloop":
        uvloop = pytest.importorskip("uvloop")

    loops = []

    async def capture_loop():
        loops.append(asyncio.get_running_loop())

    mocker.patch("main.main", side_effect=capture_loop)
    policy = asyncio.get_event_loop_policy()
    run()

    (loop,) = loops
    if selection == "uvloop":
        assert isinstance(loop, uvloop.Loop)
    else:
        assert isinstance(loop, asyncio.BaseEventLoop)
    assert loop.is_closed()
    assert asyncio.get_event_loop_policy() is policy


def test_run_falls_back_when_uvloop_is_unavailable(monkeypatch, mocker, caplog):
    monkeypatch.setenv("VULQUANTAFS_EVENT_LOOP", "uvloop")
    monkeypatch.setitem(sys.modules, "uvloop", None)
    start = mocker.patch("main.main")

    run()

    start.assert_awaited_once()
    assert "falling back to asyncio" in caplog.text


def test_run_rejects_an_invalid_event_loop(monkeypatch, mocker):
    monkeypatch.setenv("VULQUANTAFS_EVENT_LOOP", "typo")
    start = mocker.patch("main.main")

    with pytest.raises(SystemExit, match="VULQUANTAFS_EVENT_LOOP"):
        run()

    start.assert_not_called()


def test_a_ctrl_c_during_startup_says_goodbye_instead_of_raising(
    monkeypatch, mocker, caplog
):
    monkeypatch.delenv("VULQUANTAFS_EVENT_LOOP", raising=False)

    async def interrupted():
        raise KeyboardInterrupt

    mocker.patch("main.main", side_effect=interrupted)

    with caplog.at_level(logging.INFO, logger="main"):
        run()

    assert "VulquantaFS stopped. Goodbye!" in caplog.text


class TestMain:
    @pytest.mark.asyncio
    async def test_create_clients_logs_in_once_and_builds_every_filesystem(
        self, mocker
    ):
        config = Config.from_dict(CONFIG)
        tdlib = mocker.Mock()
        login = mocker.patch(
            "main.telegram.login", mocker.AsyncMock(return_value=tdlib)
        )
        stores = {}

        async def fake_create_store(store_cfg, cfg, api):
            assert cfg is config and api is tdlib
            stores[store_cfg.name] = mocker.Mock(key=store_cfg.key)
            return stores[store_cfg.name]

        mocker.patch("main.telegram.create_store", side_effect=fake_create_store)
        created = {}

        async def fake_client_create(
            filesystem, cfg, factory, encryption_cfg=None, replication=None, cache=None
        ):
            assert cfg is config
            assert encryption_cfg is config.vulquantafs.encryption
            created[filesystem.name] = await factory(cfg.stores[filesystem.primary])
            return mocker.Mock(name=filesystem.name)

        mocker.patch("main.Client.create", side_effect=fake_client_create)

        result, backends = await create_clients(config)

        login.assert_awaited_once_with(config)
        assert set(result) == {"media", "notes"}
        assert backends == [tdlib]
        assert created["media"].key == "tg:-1001"
        assert created["notes"].key == "tg:-1002"

    @pytest.mark.asyncio
    async def test_a_replication_worker_serves_every_replicated_filesystem(
        self, mocker
    ):
        for sync in ("inline", "tee", "background"):
            config = Config.from_dict(CONFIG)
            config.filesystems["media"].sync = sync
            queue = ReplicationQueue(None)
            clients = {
                name: type("C", (), {"name": name})() for name in ("media", "notes")
            }

            workers = await start_replication_workers(clients, config, queue)
            try:
                # "media" has mirrors and gets a worker for every sync
                # mode; "notes" has none and gets nothing.
                assert [w._client for w in workers] == [clients["media"]]
            finally:
                for worker in workers:
                    await worker.stop()

    @pytest.mark.asyncio
    async def test_store_factory_logs_in_to_discord_when_used(self, mocker):
        config = Config.from_dict(
            {
                **CONFIG,
                "backends": {
                    **CONFIG["backends"],
                    "discord": {"bot_token": "t"},
                },
                "stores": {
                    **CONFIG["stores"],
                    "dc-mirror": {"backend": "discord", "channel": "42"},
                },
            }
        )
        bots = [mocker.Mock()]
        discord_started = asyncio.Event()

        async def telegram_login(cfg):
            await discord_started.wait()
            return mocker.Mock()

        async def discord_login(cfg):
            discord_started.set()
            return bots

        mocker.patch("main.telegram.login", side_effect=telegram_login)
        login = mocker.patch("main.discord.login", side_effect=discord_login)
        create = mocker.patch(
            "main.discord.create_store", mocker.AsyncMock(return_value="store")
        )

        factory, backends = await asyncio.wait_for(
            create_store_factory(config), timeout=2
        )
        result = await factory(config.stores["dc-mirror"])

        login.assert_awaited_once_with(config)
        create.assert_awaited_once_with(config.stores["dc-mirror"], config, bots)
        assert result == "store"
        # Both logged-in sessions are handed back so shutdown can close them.
        assert len(backends) == 2
        assert backends[1:] == bots

    @pytest.mark.asyncio
    async def test_store_factory_rejects_unknown_backend(self, mocker):
        config = Config.from_dict(CONFIG)
        mocker.patch("main.telegram.login", mocker.AsyncMock())
        factory, _ = await create_store_factory(config)

        store_cfg = mocker.Mock(backend="carrier-pigeon")
        with pytest.raises(ValueError, match="Unsupported backend"):
            await factory(store_cfg)

    @pytest.mark.asyncio
    async def test_store_factory_skips_the_login_of_unused_backends(self, mocker):
        config = Config.from_dict(CONFIG)
        config.stores.clear()
        login = mocker.patch("main.telegram.login", mocker.AsyncMock())

        _, backends = await create_store_factory(config)

        login.assert_not_awaited()
        assert backends == []

    @pytest.mark.asyncio
    async def test_run_server(self, mocker, caplog):
        mock_uvicorn_config = mocker.patch("main.UvicornConfig")
        mock_server_class = mocker.patch("main.LoggedServer")
        mock_app = mocker.Mock()
        mock_config = mocker.Mock()
        mock_server = mocker.Mock()
        mock_server.serve = mocker.AsyncMock()

        mock_uvicorn_config.return_value = mock_config
        mock_server_class.return_value = mock_server

        with caplog.at_level(logging.INFO, logger="main"):
            await run_server(mock_app, "localhost", 8080, "Test Server")

        assert "Starting Test Server server on localhost:8080" in caplog.text
        mock_uvicorn_config.assert_called_once_with(
            mock_app,
            host="localhost",
            port=8080,
            loop="none",
            log_level="info",
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
        )
        mock_server_class.assert_called_once_with(config=mock_config)
        mock_server.serve.assert_called_once()

    @pytest.mark.asyncio
    async def test_main_closes_the_sessions_and_reports_the_shutdown(
        self, mocker, caplog
    ):
        mock_get_config = mocker.patch("main.get_config")
        mocker.patch("main.log_startup_report")
        mocker.patch("main.check_kill_switch", mocker.AsyncMock())
        mocker.patch("main.log_proxy_egress", mocker.AsyncMock())
        mock_create_clients = mocker.patch("main.create_clients")
        mock_create_app = mocker.patch("main.create_app")
        mock_run_server = mocker.patch("main.run_server")
        mocker.patch(
            "main.start_replication_workers", new=mocker.AsyncMock(return_value=[])
        )
        mocker.patch("main.start_metadata_heal_worker")
        mocker.patch("main.start_sftp_server", new=mocker.AsyncMock(return_value=None))
        watchdog = mocker.patch("main.EventLoopWatchdog").return_value
        watchdog.stop = mocker.AsyncMock()

        mock_config = mocker.Mock()
        mock_config.vulquantafs.server.host = "0.0.0.0"
        mock_config.vulquantafs.server.port = 9000
        mock_config.vulquantafs.cache.enabled = False
        mock_config.vulquantafs.listing.message_cache_size = 1024
        mock_config.replication_queue_file = None
        mock_config.network.kill_switch = False
        mock_config.network.configured = {}
        mock_config.memory.max_mb = 0
        mock_config.discord = None
        mock_config.filesystems = {}
        mock_config.vulquantafs.encryption = mocker.Mock(
            passphrase=None, passphrase_env=None, passphrase_file=None
        )

        stats = mocker.Mock()
        stats.close = mocker.AsyncMock()
        metadata_api = mocker.Mock()
        metadata_api.close = mocker.AsyncMock()
        client = mocker.Mock(
            file_api=mocker.Mock(stats=stats), metadata_api=metadata_api
        )
        mock_clients = mocker.Mock()
        mock_clients.items.return_value = [("media", client)]
        backend = mocker.Mock()
        backend.close = mocker.AsyncMock()
        mock_app = mocker.Mock()

        mock_get_config.return_value = mock_config
        mock_create_clients.return_value = (mock_clients, [backend])
        mock_create_app.return_value = mock_app
        mock_run_server.return_value = None

        with caplog.at_level(logging.INFO, logger="main"):
            await main()

        mock_get_config.assert_called_once()
        mock_create_clients.assert_called_once()
        assert mock_create_clients.call_args.args[0] is mock_config
        mock_create_app.assert_called_once()
        assert mock_create_app.call_args.args[:2] == (mock_clients, mock_config)
        mock_run_server.assert_awaited_once_with(
            mock_app, "0.0.0.0", 9000, "VulquantaFS"
        )
        stats.close.assert_awaited_once()
        metadata_api.close.assert_awaited_once()
        backend.close.assert_awaited_once()
        watchdog.stop.assert_awaited_once()
        assert "shut down successfully" in caplog.text

    @pytest.mark.asyncio
    async def test_a_store_that_never_closes_does_not_block_the_shutdown(
        self, mocker, caplog, monkeypatch
    ):
        monkeypatch.setattr(main_module, "SHUTDOWN_STEP_TIMEOUT_SECONDS", 0.05)
        mock_get_config = mocker.patch("main.get_config")
        mocker.patch("main.log_startup_report")
        mocker.patch("main.check_kill_switch", mocker.AsyncMock())
        mocker.patch("main.log_proxy_egress", mocker.AsyncMock())
        mock_create_clients = mocker.patch("main.create_clients")
        mocker.patch("main.create_app")
        mocker.patch("main.run_server", mocker.AsyncMock())
        mocker.patch(
            "main.start_replication_workers", new=mocker.AsyncMock(return_value=[])
        )
        mocker.patch("main.start_metadata_heal_worker")
        mocker.patch("main.start_sftp_server", new=mocker.AsyncMock(return_value=None))
        watchdog = mocker.patch("main.EventLoopWatchdog").return_value
        watchdog.stop = mocker.AsyncMock()

        mock_config = mocker.Mock()
        mock_config.vulquantafs.server.host = "0.0.0.0"
        mock_config.vulquantafs.server.port = 9000
        mock_config.vulquantafs.cache.enabled = False
        mock_config.vulquantafs.listing.message_cache_size = 1024
        mock_config.replication_queue_file = None
        mock_config.network.kill_switch = False
        mock_config.network.configured = {}
        mock_config.memory.max_mb = 0
        mock_config.discord = None
        mock_config.filesystems = {}
        mock_config.vulquantafs.encryption = mocker.Mock(
            passphrase=None, passphrase_env=None, passphrase_file=None
        )

        async def hang():
            await asyncio.sleep(30)

        stats = mocker.Mock()
        stats.close = hang
        client = mocker.Mock(file_api=mocker.Mock(stats=stats), metadata_api=None)
        mock_clients = mocker.Mock()
        mock_clients.items.return_value = [("media", client)]

        mock_get_config.return_value = mock_config
        mock_create_clients.return_value = (mock_clients, [])

        with caplog.at_level(logging.INFO, logger="main"):
            await main()

        assert "did not finish within" in caplog.text
        watchdog.stop.assert_awaited_once()
        assert "shut down successfully" in caplog.text


class TestKillSwitch:
    @staticmethod
    async def _accept(_, writer):
        writer.close()

    @pytest.mark.asyncio
    async def test_the_kill_switch_refuses_to_start_past_a_dead_proxy(self):
        config = Config.from_dict(
            {
                **CONFIG,
                "network": {
                    "kill_switch": True,
                    "backends": {"telegram": "socks5://127.0.0.1:9"},
                },
            }
        )

        with pytest.raises(SystemExit, match="kill_switch is on"):
            await check_kill_switch(config)

    @pytest.mark.asyncio
    async def test_the_kill_switch_passes_a_reachable_proxy(self):
        server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            config = Config.from_dict(
                {
                    **CONFIG,
                    "network": {
                        "kill_switch": True,
                        "backends": {
                            "telegram": f"socks5://user:pass@127.0.0.1:{port}"
                        },
                    },
                }
            )

            await check_kill_switch(config)
        finally:
            server.close()
            await server.wait_closed()

    @pytest.mark.asyncio
    async def test_the_kill_switch_only_checks_platforms_in_use(self):
        config = Config.from_dict(
            {
                **CONFIG,
                "network": {
                    "kill_switch": True,
                    # Telegram is used, GitHub is not; the dead GitHub proxy
                    # must not stop the start-up.
                    "backends": {
                        "telegram": "socks5://127.0.0.1:9",
                        "github": "http://127.0.0.1:9",
                    },
                },
            }
        )
        config.network.telegram = None

        await check_kill_switch(config)

    @pytest.mark.asyncio
    async def test_the_kill_switch_off_skips_the_proxy_check(self):
        config = Config.from_dict(
            {
                **CONFIG,
                "network": {
                    "kill_switch": False,
                    "backends": {"telegram": "socks5://127.0.0.1:9"},
                },
            }
        )

        await check_kill_switch(config)


class TestShutdown:
    @pytest.mark.asyncio
    async def test_a_step_that_never_finishes_is_abandoned(self, monkeypatch, caplog):
        monkeypatch.setattr(main_module, "SHUTDOWN_STEP_TIMEOUT_SECONDS", 0.05)

        async def hang():
            await asyncio.sleep(30)

        with caplog.at_level(logging.INFO, logger="main"):
            await main_module.shutdown_step("closing a hung session", hang)

        assert "closing a hung session" in caplog.text
        assert "did not finish within" in caplog.text

    @pytest.mark.asyncio
    async def test_a_failing_step_does_not_stop_the_shutdown(self, caplog):
        calls = []

        async def boom():
            calls.append("boom")
            raise RuntimeError("session already gone")

        async def ok():
            calls.append("ok")

        with caplog.at_level(logging.INFO, logger="main"):
            await main_module.shutdown_step("closing the first session", boom)
            await main_module.shutdown_step("closing the second session", ok)

        assert calls == ["boom", "ok"]
        assert "session already gone" in caplog.text

    @pytest.mark.asyncio
    async def test_leftover_tasks_are_cancelled(self):
        started = asyncio.Event()

        async def lingering():
            started.set()
            await asyncio.sleep(30)

        task = asyncio.create_task(lingering())
        await started.wait()

        await main_module.cancel_leftover_tasks()

        assert task.cancelled()


class TestLoggedServer:
    @pytest.mark.asyncio
    async def test_the_shutdown_phase_is_narrated(self, mocker, caplog):
        mocker.patch("uvicorn.server.Server.shutdown", new=mocker.AsyncMock())
        server = LoggedServer(mocker.Mock())

        with caplog.at_level(logging.INFO, logger="main"):
            await server.shutdown(None)

        assert (
            "open client connections get up to "
            f"{GRACEFUL_SHUTDOWN_SECONDS} seconds to finish" in caplog.text
        )
        assert "the backends and the background workers are closed next" in caplog.text

    def test_the_first_shutdown_signal_is_announced(self, mocker, caplog):
        server = LoggedServer(mocker.Mock())

        with caplog.at_level(logging.INFO, logger="main"):
            server.handle_exit(signal.SIGINT, None)

        assert "shutting down cleanly" in caplog.text
        assert server.should_exit is True
        main_module.heartbeat.stop()

    def test_a_second_shutdown_signal_forces_the_exit(self, mocker, caplog):
        server = LoggedServer(mocker.Mock())
        server.should_exit = True

        with caplog.at_level(logging.INFO, logger="main"):
            server.handle_exit(signal.SIGINT, None)

        assert "Shutdown forced; the remaining connections are dropped" in caplog.text
        assert server.force_exit is True

    def test_the_heartbeat_keeps_beating_until_it_is_stopped(self, monkeypatch, caplog):
        monkeypatch.setattr(main_module, "SHUTDOWN_HEARTBEAT_SECONDS", 0.01)
        beat = main_module._ShutdownHeartbeat(interval=0.01)

        with caplog.at_level(logging.INFO, logger="main"):
            beat.start()
            time.sleep(0.05)
            beat.stop()

        assert caplog.text.count("Still shutting down...") >= 2


class TestStartupFailure:
    """A boot that cannot finish says why, instead of dumping the wrapper.

    The start-up work runs in task groups, so the reason it failed arrives
    as an ``ExceptionGroup`` whose traceback shows ``main.py:61 async with
    asyncio.TaskGroup()`` rather than the backend that could not log in.
    """

    def test_the_reasons_are_unwrapped_from_nested_groups(self):
        inner = ExceptionGroup("login", [TechnicalError("Discord login failed")])
        outer = BaseExceptionGroup("boot", [inner, ValueError("bad config")])

        failures = main_module._failures_in(outer)

        assert [type(failure) for failure in failures] == [
            TechnicalError,
            ValueError,
        ]

    def test_a_plain_error_is_its_own_reason(self):
        error = ValueError("bad config")
        assert main_module._failures_in(error) == [error]

    def test_run_reports_the_failure_and_exits_non_zero(self, mocker, caplog):
        mocker.patch(
            "main.asyncio.run",
            side_effect=BaseExceptionGroup(
                "boot",
                [TechnicalError("Discord login failed after 5 attempts")],
            ),
        )

        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as raised:
            run()

        assert raised.value.code == 1
        assert "VulquantaFS could not start" in caplog.text
        assert "Discord login failed after 5 attempts" in caplog.text

    def test_a_cancelled_boot_still_says_goodbye(self, mocker, caplog):
        mocker.patch(
            "main.asyncio.run",
            side_effect=BaseExceptionGroup("boot", [KeyboardInterrupt()]),
        )

        with caplog.at_level(logging.INFO):
            run()

        assert "VulquantaFS stopped. Goodbye!" in caplog.text
