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
    check_network,
    create_clients,
    create_store_factory,
    main,
    run,
    run_server,
    start_replication_workers,
)
from vulquantafs.config import Config
from vulquantafs.core.replication import ReplicationQueue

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


def test_a_failed_boot_names_every_group_cause_and_exits_1(monkeypatch, mocker, caplog):
    """The backend logins run in a task group, so their failures arrive
    as an exception group; each cause gets its own start-up line and the
    process still exits 1."""
    monkeypatch.setenv("VULQUANTAFS_EVENT_LOOP", "asyncio")
    group = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [ValueError("telegram login failed"), ConnectionError("discord unreachable")],
    )
    mocker.patch("main.main", side_effect=group)

    with pytest.raises(SystemExit) as exit_info:
        run()

    assert exit_info.value.code == 1
    assert "VulquantaFS could not start: telegram login failed" in caplog.text
    assert "VulquantaFS could not start: discord unreachable" in caplog.text


def test_nested_failure_groups_are_flattened_per_cause(monkeypatch, mocker, caplog):
    monkeypatch.setenv("VULQUANTAFS_EVENT_LOOP", "asyncio")
    group = ExceptionGroup(
        "boot",
        [
            ExceptionGroup(
                "logins",
                [ValueError("telegram login failed"), TimeoutError("discord login")],
            ),
            OSError("sftp port taken"),
        ],
    )
    mocker.patch("main.main", side_effect=group)

    with pytest.raises(SystemExit) as exit_info:
        run()

    assert exit_info.value.code == 1
    for cause in (
        "telegram login failed",
        "discord login",
        "sftp port taken",
    ):
        assert f"VulquantaFS could not start: {cause}" in caplog.text


def test_a_single_boot_failure_is_logged_and_exits_1(monkeypatch, mocker, caplog):
    monkeypatch.setenv("VULQUANTAFS_EVENT_LOOP", "asyncio")
    mocker.patch("main.main", side_effect=ValueError("config broken"))

    with pytest.raises(SystemExit) as exit_info:
        run()

    assert exit_info.value.code == 1
    assert "VulquantaFS could not start: config broken" in caplog.text


class TestMain:
    @staticmethod
    async def _accept(_, writer):
        writer.close()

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
        # The Telegram session is closed alongside the Discord bots.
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
    async def test_main(self, mocker):
        # Setup mocks
        mock_get_config = mocker.patch("main.get_config")
        mock_create_clients = mocker.patch("main.create_clients")
        mock_create_app = mocker.patch("main.create_app")
        mock_run_server = mocker.patch("main.run_server")
        mocker.patch(
            "main.start_replication_workers",
            new=mocker.AsyncMock(return_value=[]),
        )
        mock_config = mocker.Mock()
        mock_config.vulquantafs.server.host = "0.0.0.0"
        mock_config.vulquantafs.server.port = 9000
        mock_config.vulquantafs.cache.enabled = False
        mock_config.vulquantafs.listing.message_cache_size = 1024
        mock_config.replication_queue_file = None
        mock_config.memory.max_mb = None
        mock_config.network.kill_switch = False
        mock_config.network.configured = {}
        mock_config.uses_backend = {"telegram": False, "discord": False}
        mock_config.filesystems = {}

        mock_clients = mocker.Mock()
        stats = mocker.Mock()
        stats.close = mocker.AsyncMock()
        metadata_api = mocker.Mock()
        metadata_api.close = mocker.AsyncMock()
        mock_client = mocker.Mock(
            file_api=mocker.Mock(stats=stats), metadata_api=metadata_api
        )
        mock_clients.values.return_value = [mock_client]
        mock_clients.items.return_value = [("fs", mock_client)]
        backend = mocker.Mock()
        backend.close = mocker.AsyncMock()
        mock_app = mocker.Mock()

        mock_get_config.return_value = mock_config
        mock_create_clients.return_value = (mock_clients, [backend])
        mock_create_app.return_value = mock_app
        mock_run_server.return_value = None

        # Call function
        await main()

        # Assertions
        mock_get_config.assert_called_once()
        mock_create_clients.assert_called_once()
        assert mock_create_clients.call_args.args[0] is mock_config
        mock_create_app.assert_called_once()
        assert mock_create_app.call_args.args[:2] == (mock_clients, mock_config)
        mock_run_server.assert_called_once_with(
            mock_app, "0.0.0.0", 9000, "VulquantaFS"
        )
        stats.close.assert_awaited_once()
        backend.close.assert_awaited_once()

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
            await check_network(config)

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

            await check_network(config)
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
                    # Telegram is used, GitHub is not; the dead GitHub
                    # proxy must not stop the start-up.
                    "backends": {
                        "telegram": "socks5://127.0.0.1:9",
                        "github": "http://127.0.0.1:9",
                    },
                },
            }
        )
        config.network.telegram = None

        await check_network(config)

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

        await check_network(config)

    @pytest.mark.asyncio
    async def test_a_scheme_the_platform_cannot_speak_stops_the_start_up(self):
        # Telethon and Pyrogram ride python-socks, which knows no
        # https tunnels; the server must say so before any login.
        config = Config.from_dict(
            {
                **CONFIG,
                "network": {
                    "kill_switch": False,
                    "backends": {"telegram": "https://proxy.example:8443"},
                },
            }
        )

        with pytest.raises(SystemExit, match="network.backends.telegram"):
            await check_network(config)

    @pytest.mark.asyncio
    async def test_an_https_proxy_is_fine_for_github(self):
        config = Config.from_dict(
            {
                **CONFIG,
                "network": {
                    "kill_switch": False,
                    "backends": {"github": "https://proxy.example:8443"},
                },
            }
        )

        await check_network(config)


class TestLoggedServer:
    @pytest.mark.asyncio
    async def test_the_shutdown_phase_is_narrated(self, mocker, caplog):
        mocker.patch("uvicorn.server.Server.shutdown", new=mocker.AsyncMock())
        server = LoggedServer(mocker.Mock())

        with caplog.at_level(logging.INFO, logger="main"):
            await server.shutdown(None)

        assert (
            f"open client connections get up to "
            f"{GRACEFUL_SHUTDOWN_SECONDS} seconds to finish" in caplog.text
        )
        assert "the backends and the background workers are closed next" in caplog.text


class TestShutdownSignals:
    def test_the_first_shutdown_signal_is_announced(self, mocker, caplog):
        server = LoggedServer(mocker.Mock())

        with caplog.at_level(logging.INFO, logger="main"):
            server.handle_exit(signal.SIGINT, None)

        assert (
            "Shutdown signal received; VulquantaFS is shutting down "
            "cleanly (press Ctrl+C again to force it)" in caplog.text
        )
        assert server.should_exit is True
        main_module._stop_heartbeat()
        assert main_module._heartbeat_thread is None

    def test_a_second_shutdown_signal_forces_the_exit(self, mocker, caplog):
        server = LoggedServer(mocker.Mock())
        server.should_exit = True

        with caplog.at_level(logging.INFO, logger="main"):
            server.handle_exit(signal.SIGINT, None)

        assert "Shutdown forced; the remaining connections are dropped" in caplog.text
        assert server.force_exit is True

    def test_the_heartbeat_keeps_beating_until_it_is_stopped(self, monkeypatch, caplog):
        monkeypatch.setattr(main_module, "SHUTDOWN_HEARTBEAT_SECONDS", 0.01)

        with caplog.at_level(logging.INFO, logger="main"):
            main_module._start_heartbeat()
            time.sleep(0.05)
            main_module._stop_heartbeat()

        assert caplog.text.count("Still shutting down...") >= 2

    async def test_a_cleanup_step_that_never_finishes_is_abandoned(
        self, monkeypatch, caplog
    ):
        monkeypatch.setattr(main_module, "SHUTDOWN_STEP_TIMEOUT_SECONDS", 0.05)

        async def hang():
            await asyncio.sleep(30)

        with caplog.at_level(logging.INFO, logger="main"):
            await main_module._shutdown_step(
                logging.getLogger("main"), "closing a hung session", hang
            )

        assert (
            "closing a hung session: did not finish within 0s; it is "
            "abandoned and the shutdown continues" in caplog.text
        )

    async def test_leftover_tasks_are_cancelled(self, caplog):
        released = asyncio.Event()

        async def linger():
            try:
                await released.wait()
            except asyncio.CancelledError:
                return

        task = asyncio.create_task(linger())

        with caplog.at_level(logging.INFO, logger="main"):
            await main_module._cancel_leftover_tasks(logging.getLogger("main"))

        assert task.cancelled()
        assert "ignored the shutdown" not in caplog.text

    def test_a_sigint_during_the_cleanup_is_ignored(self, caplog, monkeypatch):
        monkeypatch.setattr(main_module, "_cleanup_ctrl_c_presses", 0)
        main_module._shutdown_cleanup_running.set()
        try:
            with caplog.at_level(logging.INFO, logger="main"):
                main_module._handle_sigint(signal.SIGINT, None)
        finally:
            main_module._shutdown_cleanup_running.clear()

        assert (
            "The shutdown is already running; every remaining step is "
            "bounded, there is nothing to wait out" in caplog.text
        )

    def test_a_second_sigint_during_the_cleanup_force_exits(self, caplog, monkeypatch):
        monkeypatch.setattr(main_module, "_cleanup_ctrl_c_presses", 1)
        main_module._shutdown_cleanup_running.set()
        try:
            with caplog.at_level(logging.INFO, logger="main"):
                main_module._handle_sigint(signal.SIGINT, None)
        finally:
            main_module._shutdown_cleanup_running.clear()

        assert "Force exit; the cleanup was abandoned mid-way" in caplog.text

    def test_a_sigint_outside_the_cleanup_raises(self):
        assert main_module._shutdown_cleanup_running.is_set() is False

        with pytest.raises(KeyboardInterrupt):
            main_module._handle_sigint(signal.SIGINT, None)

    def test_the_goodbye_boxes_the_success_verdict(self, caplog):
        with caplog.at_level(logging.INFO, logger="main"):
            main_module._log_goodbye(logging.getLogger("main"), 3.2)

        text = "\n".join(record.getMessage() for record in caplog.records)
        assert "VulquantaFS shut down successfully in 3.2s. Goodbye!" in text
        assert "┌" in text and "└" in text
