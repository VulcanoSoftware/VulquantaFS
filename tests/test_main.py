import asyncio
import sys
from typing import Any, Dict

import pytest
from python_socks import ProxyError

from main import (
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

    async def capture_loop(*_):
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

        result = await create_clients(config)

        login.assert_awaited_once_with(config)
        assert set(result) == {"media", "notes"}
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

        factory = await asyncio.wait_for(create_store_factory(config), timeout=2)
        result = await factory(config.stores["dc-mirror"])

        login.assert_awaited_once_with(config)
        create.assert_awaited_once_with(config.stores["dc-mirror"], config, bots)
        assert result == "store"

    @pytest.mark.asyncio
    async def test_store_factory_rejects_unknown_backend(self, mocker):
        config = Config.from_dict(CONFIG)
        mocker.patch("main.telegram.login", mocker.AsyncMock())
        factory = await create_store_factory(config)

        store_cfg = mocker.Mock(backend="carrier-pigeon")
        with pytest.raises(ValueError, match="Unsupported backend"):
            await factory(store_cfg)

    @pytest.mark.asyncio
    async def test_store_factory_skips_the_login_of_unused_backends(self, mocker):
        config = Config.from_dict(CONFIG)
        config.stores.clear()
        login = mocker.patch("main.telegram.login", mocker.AsyncMock())

        await create_store_factory(config)

        login.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_run_server(self, mocker):
        # Setup mocks
        mock_get_logger = mocker.patch("main.logging.getLogger")
        mock_uvicorn_config = mocker.patch("main.UvicornConfig")
        mock_server_class = mocker.patch("main.ManagedServer")
        mock_app = mocker.Mock()
        mock_logger = mocker.Mock()
        mock_config = mocker.Mock()
        mock_server = mocker.Mock()
        mock_server.serve = mocker.AsyncMock()

        mock_get_logger.return_value = mock_logger
        mock_uvicorn_config.return_value = mock_config
        mock_server_class.return_value = mock_server

        # Call function
        await run_server(mock_app, "localhost", 8080, "Test Server")

        # Assertions
        mock_logger.info.assert_called_once_with(
            "Starting Test Server server on localhost:8080"
        )
        mock_uvicorn_config.assert_called_once_with(
            mock_app,
            host="localhost",
            port=8080,
            loop="none",
            log_level="info",
            timeout_graceful_shutdown=10,
        )
        mock_server_class.assert_called_once_with(config=mock_config)
        mock_server.serve.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_failed_start_logs_each_cause_and_exits_with_1(
        self, mocker, caplog
    ):
        config = Config.from_dict(CONFIG)
        mocker.patch("main.get_config", return_value=config)
        mocker.patch("main.log_startup_report")

        async def failing_logins(*args, **kwargs):
            raise ExceptionGroup(
                "unhandled errors in a TaskGroup",
                [
                    ProxyError("Host unreachable", 4),
                    ExceptionGroup("inner", [ValueError("bad token")]),
                ],
            )

        mocker.patch("main.create_store_factory", side_effect=failing_logins)

        with pytest.raises(SystemExit) as exit_info:
            await main()

        assert exit_info.value.code == 1
        messages = [r.getMessage() for r in caplog.records]
        assert "VulquantaFS could not start: ProxyError: Host unreachable" in messages
        assert "VulquantaFS could not start: ValueError: bad token" in messages

    @pytest.mark.asyncio
    async def test_main(self, mocker):
        config = Config.from_dict(CONFIG)
        mocker.patch("main.get_config", return_value=config)
        report = mocker.patch("main.log_startup_report")
        mocker.patch("main.create_store_factory", mocker.AsyncMock())
        order = []

        def closing(name):
            return mocker.AsyncMock(side_effect=lambda: order.append(name))

        async def fake_client_create(filesystem, *args, **kwargs):
            client = mocker.Mock()
            client.file_api.stats.close = closing(f"stats {filesystem.name}")
            client.metadata_api.close = closing(f"metadata {filesystem.name}")
            return client

        mocker.patch("main.Client.create", side_effect=fake_client_create)
        mock_create_app = mocker.patch("main.create_app")
        mock_run_server = mocker.patch("main.run_server")
        mocker.patch("main.start_sftp_server", mocker.AsyncMock(return_value=None))
        mocker.patch(
            "main.start_replication_workers",
            new=mocker.AsyncMock(return_value=[]),
        )

        await main()

        report.assert_called_once_with(config)
        clients, passed_config = mock_create_app.call_args.args[:2]
        assert set(clients) == {"media", "notes"} and passed_config is config
        mock_run_server.assert_called_once_with(
            mock_create_app.return_value, "0.0.0.0", 8080, "VulquantaFS", mocker.ANY
        )
        # Per file system the stats are written before the metadata closes.
        assert order == [
            "stats notes",
            "metadata notes",
            "stats media",
            "metadata media",
        ]
