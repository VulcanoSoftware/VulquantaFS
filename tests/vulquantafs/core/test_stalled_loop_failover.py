"""The 1ba714c outage-test incident, in miniature.

A single-CPU host froze the event loop for 15 s while Telegram was
unreachable. Every live deadline -- Discord's 12 s part bound, the 8 s
descriptor window, Telegram's RPC bound -- expired the moment the loop
resumed, so both stores looked dead at once and the upload failed with
``SSH_FX_FAILURE`` instead of completing on the healthy mirror. With the
watchdog compensating the bounds for the frozen seconds, the same
sequence ends on the Discord acting store.
"""

import asyncio
import time
from contextlib import AsyncExitStack

import asyncssh
import pytest

from tests.fakes.store import FakeStore
from tests.vulquantafs.backends.discord.test_store import FakeBot, FakeChannel
from tests.vulquantafs.core.test_write_failover import (
    config_dict,
    settled_initial_push,
    tree,
)
from vulquantafs.app.sftp.server import TGFSSFTPServer
from vulquantafs.auth.user import AdminUser
from vulquantafs.backends.discord.store import DiscordStore
from vulquantafs.config import Config
from vulquantafs.core.client import Client
from vulquantafs.errors import RpcTimeoutError
from vulquantafs.utils.watchdog import EventLoopWatchdog

pytestmark = pytest.mark.asyncio

# The stall: longer than the patched live part bound (0.2 s), so a wall
# clock deadline expires while the loop is frozen. The send then needs
# STALL_TAIL_SECONDS more of healthy time, which fits the bound only
# when the frozen seconds are handed back.
STALL_SECONDS = 0.5
STALL_TAIL_SECONDS = 0.15


class TestStalledLoopFailover:
    async def test_a_loop_stall_does_not_cost_the_mirror_failover(
        self, tmp_path, mocker
    ):
        raw = config_dict()
        raw["filesystems"]["media"].update(sync="tee")
        raw["vulquantafs"]["transfer"] = {}
        config = Config.from_dict(raw)
        tg = FakeStore(
            key=config.stores["tg-main"].key,
            backend_name="telegram",
            max_part_bytes=16384,
        )
        discord_channel = FakeChannel()
        discord_first_part = asyncio.Event()
        # The stall arms only once the client is up, so the startup
        # metadata push does not absorb it.
        stall_armed = [False]

        class Bot(FakeBot):
            async def send_file(self, channel_id, data, name, caption=""):
                if (
                    stall_armed[0]
                    and name.startswith("[part1]")
                    and not discord_first_part.is_set()
                ):
                    # The frozen host: the loop stops mid-send for far
                    # longer than the live part bound below, and the HTTP
                    # answer is slow on top of it -- exactly the 20 s
                    # confirms the outage test saw. The send's healthy
                    # time stays within the bound; the frozen time must
                    # not count against it.
                    time.sleep(STALL_SECONDS)
                    discord_first_part.set()
                    await asyncio.sleep(STALL_TAIL_SECONDS)
                return await super().send_file(channel_id, data, name, caption)

        dc = DiscordStore(
            [Bot(1, discord_channel), Bot(2, discord_channel)],
            98_800,
            key=config.stores["dc-spare"].key,
            max_part_bytes=512,
            max_concurrent_uploads=2,
        )

        async def stores(cfg):
            return tg if cfg.backend == "telegram" else dc

        mocker.patch.object(type(config.vulquantafs.transfer), "tee_buffer_bytes", 4096)
        # The live part bound a stall must not burn (production: 12 s).
        mocker.patch("vulquantafs.backends.discord.store.LIVE_PART_TIMEOUT_S", 0.2)
        client = await Client.create(config.filesystems["media"], config, stores)
        await settled_initial_push(client)

        # Telegram stays silent through the stall and answers afterwards
        # the way an unreachable MTProto connection does: too late, and as
        # an RpcTimeoutError. The Discord copy is the only complete one.
        async def silent_primary(msg):
            await asyncio.sleep(0.75)
            raise RpcTimeoutError(
                "Telegram did not answer part 0 of [part1]stall.bin within 15s"
            )

        mocker.patch.object(tg, "upload", side_effect=silent_primary)

        data = bytes((i // 53) % 251 for i in range(48 * 1024))

        class NoAuth(asyncssh.SSHServer):
            def begin_auth(self, username: str) -> bool:
                return False

        def factory(chan):
            server = TGFSSFTPServer(chan, {"media": client}, config)
            server._user = AdminUser("admin")
            return server

        # A watchdog with production's 1 s heartbeat would never see a
        # half-second stall; the interval is a constructor knob for this.
        dog = EventLoopWatchdog(
            interval=0.05, warn_after=60, dump_after=60, record_after=0.1
        )
        dog.start()
        stall_armed[0] = True
        try:
            async with AsyncExitStack() as stack:
                listener = await stack.enter_async_context(
                    asyncssh.listen(
                        "127.0.0.1",
                        0,
                        server_factory=NoAuth,
                        server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
                        sftp_factory=factory,
                    )
                )
                conn = await stack.enter_async_context(
                    asyncssh.connect(
                        "127.0.0.1",
                        listener.get_port(),
                        username="test",
                        known_hosts=None,
                    )
                )
                sftp = await stack.enter_async_context(conn.start_sftp_client())
                handle = await sftp.open("/media/stall.bin", "wb")
                for offset in range(0, len(data), 8192):
                    await asyncio.wait_for(
                        handle.write(data[offset : offset + 8192], offset), 10
                    )
                await asyncio.wait_for(handle.close(), 10)
                async with await sftp.open("/media/stall.bin", "rb") as downloaded:
                    assert await downloaded.read() == data
        finally:
            await dog.stop()
        assert dog.stalled_between(0, time.monotonic()) >= STALL_SECONDS - 0.1

        fr = tree(client).find_file("stall.bin")
        assert fr is not None
        version = (await client.file_api.desc(fr)).get_latest_version()
        # The write completed on the acting store, not nowhere.
        assert version.store == dc.key and fr.store == dc.key
        assert not version.mirrors.get(tg.key)
