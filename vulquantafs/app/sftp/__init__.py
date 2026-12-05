import logging
import shutil
import tempfile
from typing import Optional

import asyncssh

from vulquantafs.config import Config, SFTPConfig
from vulquantafs.core import Clients

from .host_key import load_or_create_host_key
from .server import (
    SessionRegistry,
    TGFSSFTPServer,
    TGFSSSHServer,
    make_server_factory,
    make_sftp_factory,
)

logger = logging.getLogger(__name__)

MIB = 1024 * 1024
LOGIN_TIMEOUT_SECONDS = 30


async def start_sftp_server(
    clients: Clients,
    config: Config,
    sessions: Optional[SessionRegistry] = None,
) -> Optional[asyncssh.SSHAcceptor]:
    """Start the SFTP listener, or return ``None`` when it is switched off.

    The listener keeps serving in the background of the running event loop,
    next to the HTTP server, and is handed back so the caller can shut it
    down again.
    """
    sftp_cfg = config.vulquantafs.sftp
    if not sftp_cfg.enabled:
        logger.info("SFTP server is disabled")
        return None

    host_key = load_or_create_host_key(sftp_cfg.host_key_file)
    _warn_when_buffer_disk_is_small(sftp_cfg)

    acceptor = await asyncssh.listen(
        host=sftp_cfg.host,
        port=sftp_cfg.port,
        server_factory=make_server_factory(config, sessions),
        server_host_keys=[host_key],
        sftp_factory=make_sftp_factory(clients, config),
        allow_scp=True,
        # Unauthenticated connections count towards the session cap too.
        login_timeout=LOGIN_TIMEOUT_SECONDS,
    )

    logger.info("Starting SFTP server on %s:%s", sftp_cfg.host, sftp_cfg.port)
    return acceptor


def _warn_when_buffer_disk_is_small(sftp_cfg: SFTPConfig) -> None:
    """Warn when the disk behind ``upload_buffer_dir`` cannot hold what one
    upload may stage there, so the surprise lands at startup and not in the
    middle of a transfer. Uploads enforce this cap themselves -- the
    effective bound is the smaller of the configured gap and the free
    space, so that is what the message reports."""
    buffer_dir = sftp_cfg.upload_buffer_dir or tempfile.gettempdir()
    free = shutil.disk_usage(buffer_dir).free
    if free < sftp_cfg.max_ahead_gap_bytes:
        logger.warning(
            "Only %.0f MiB free on the disk of sftp.upload_buffer_dir (%s); "
            "a single upload may stage up to %.0f MiB there before it fails",
            free / MIB,
            buffer_dir,
            min(free, sftp_cfg.max_ahead_gap_bytes) / MIB,
        )


__all__ = [
    "TGFSSFTPServer",
    "TGFSSSHServer",
    "SessionRegistry",
    "start_sftp_server",
]
