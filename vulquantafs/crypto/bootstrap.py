"""Bootstrap helpers that wire :mod:`vulquantafs.crypto` into the runtime config.

This module is intentionally tiny -- it lives outside the ``crypto`` package
so that pulling it in does not force everyone to take the Argon2 / OpenSSL
dependencies at import time.
"""

from __future__ import annotations

import logging
import os
import secrets

from vulquantafs.config import EncryptionConfig
from vulquantafs.crypto.kdf import (
    MASTER_SALT_SIZE,
    MasterKey,
    derive_master_key,
    fingerprint,
)
from vulquantafs.utils.files import write_private

logger = logging.getLogger(__name__)


def _load_or_create_master_salt(path: str) -> bytes:
    """Load the master salt from ``path`` or create it on first run.

    The salt is *not* secret. We persist it with mode 0600 anyway, just to
    keep it neatly grouped with other VulquantaFS state.
    """
    if os.path.exists(path):
        with open(path, "rb") as fh:
            salt = fh.read()
        if len(salt) < 8:
            raise ValueError(
                f"master salt file '{path}' is too short ({len(salt)} bytes)"
            )
        return salt

    logger.info("Generating fresh master salt at %s", path)
    salt = secrets.token_bytes(MASTER_SALT_SIZE)
    # Everything uploaded from here on needs this file: on the disk, and whole.
    write_private(path, salt)
    return salt


def load_master_key(cfg: EncryptionConfig) -> MasterKey:
    """Resolve the passphrase, load/persist the salt, derive the master key.

    Logs a short fingerprint (not the key) so operators can confirm at a
    glance that the same key is being used after a restart.
    """
    passphrase = cfg.resolve_passphrase()
    salt = _load_or_create_master_salt(cfg.master_salt_file)
    master = derive_master_key(passphrase, salt=salt)
    logger.info(
        "Master key ready (fingerprint=%s, salt=%s)",
        fingerprint(master.key),
        cfg.master_salt_file,
    )
    return master
