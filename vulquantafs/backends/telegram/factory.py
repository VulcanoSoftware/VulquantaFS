"""Logins and store construction for the Telegram backend."""

import asyncio
import logging

from vulquantafs.config import Config, StoreConfig
from vulquantafs.config_ext import load_ext_config

from .impl import pyrogram, telethon
from .interface import TDLibApi
from .store import TelegramStore

logger = logging.getLogger(__name__)


async def login(config: Config) -> TDLibApi:
    """Log the configured bots (and the optional user account) in."""
    # Per-service outbound proxy (issue #30): every Telegram connection
    # this process opens -- account, bots and pooled extras alike --
    # goes through it when configured, never directly.
    proxy_url = load_ext_config().network.for_service("telegram").proxy
    if config.telegram.lib == "pyrogram":
        return TDLibApi(
            account=(
                pyrogram.PyrogramAPI(
                    await pyrogram.login_as_account(config, proxy_url=proxy_url)
                )
                if config.telegram.account
                else None
            ),
            bots=[
                pyrogram.PyrogramAPI(bot)
                for bot in await pyrogram.login_as_bots(config, proxy_url=proxy_url)
            ],
        )

    account = None
    if config.telegram.account:
        account_client = await telethon.login_as_account(config, proxy_url=proxy_url)
        account = telethon.TelethonAPI(
            account_client,
            await telethon.open_extra_connections(
                config, account_client, proxy_url=proxy_url
            ),
        )

    clients = await telethon.login_as_bots(config, proxy_url=proxy_url)
    if config.vulquantafs.transfer.connection_pool_size > 1:
        logger.info("Telegram: warming up optional transfer connections")
    extras = await asyncio.gather(
        *(
            telethon.open_extra_connections(config, bot, proxy_url=proxy_url)
            for bot in clients
        )
    )
    bots = [
        telethon.TelethonAPI(bot, pool)
        for bot, pool in zip(clients, extras, strict=True)
    ]

    return TDLibApi(account=account, bots=bots)


async def create_store(
    store_cfg: StoreConfig, config: Config, tdlib_api: TDLibApi
) -> TelegramStore:
    """Bind a store config to a live channel through the logged-in bots."""
    resolved = await tdlib_api.next_bot.resolve_channel_id(store_cfg.channel)
    premium_upload = bool(
        config.telegram.account
        and config.telegram.account.used_to_upload
        and tdlib_api.account is not None
        and (await tdlib_api.account.get_me()).is_premium
    )
    return TelegramStore(
        tdlib_api, resolved, key=store_cfg.key, premium_upload=premium_upload
    )
