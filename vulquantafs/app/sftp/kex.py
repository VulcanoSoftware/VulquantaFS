"""Which SSH key exchange algorithms the SFTP server offers.

A recorded session that used only a classical key exchange can be decrypted
once a large quantum computer exists. The post-quantum algorithms are hybrids
with X25519 or a NIST curve, so they are never weaker than the classical ones.
"""

import logging
from typing import Callable, List, Optional

import asyncssh
from asyncssh.kex import get_default_kex_algs, get_kex_algs

from vulquantafs.config import SFTPConfig

logger = logging.getLogger(__name__)

PREFERRED = ("mlkem768x25519-sha256", "sntrup761x25519-sha512")
# The name OpenSSH 8.5 up to 9.8 know sntrup761x25519-sha512 by.
ALIASES = {"sntrup761x25519-sha512": "sntrup761x25519-sha512@openssh.com"}


def is_post_quantum(algorithm: str) -> bool:
    return algorithm.startswith(("mlkem", "sntrup"))


def select_algorithms(sftp: SFTPConfig) -> List[str]:
    """What to offer, in order; raises ``ValueError`` when nothing is left."""
    supported = [name.decode("ascii") for name in get_kex_algs()]
    defaults = [name.decode("ascii") for name in get_default_kex_algs()]

    wanted: List[str] = []
    for name in sftp.kex_algorithms or [*PREFERRED, *defaults]:
        wanted.append(name)
        if name in ALIASES:
            wanted.append(ALIASES[name])

    offered: List[str] = []
    for name in dict.fromkeys(wanted):
        if name in supported:
            offered.append(name)
        elif name not in ALIASES.values():
            logger.warning(
                "SFTP: this installation does not support the key exchange "
                "algorithm %s, so it is not offered%s",
                name,
                " (it needs the liboqs library)" if name.startswith("sntrup") else "",
            )
    if not sftp.classical_kex_fallback:
        offered = [name for name in offered if is_post_quantum(name)]
    if not offered:
        raise ValueError(
            "no usable key exchange algorithm is left; check sftp.kex_algorithms "
            "and sftp.classical_kex_fallback"
        )
    if not any(map(is_post_quantum, offered)):
        logger.warning("SFTP: no post-quantum key exchange algorithm is offered")
    return offered


def report_negotiated(
    conn: asyncssh.SSHServerConnection, report: Callable[[str], None]
) -> None:
    """Call ``report`` with the algorithm of every key exchange of ``conn``.

    asyncssh has no public way to ask for it and forgets it as soon as the new
    keys are in use, so this looks at the moment it switches to them.
    """
    switch_keys = conn.send_newkeys

    def send_newkeys(k: bytes, h: bytes) -> None:
        algorithm: Optional[bytes] = getattr(
            getattr(conn, "_kex", None), "algorithm", None
        )
        report(algorithm.decode("ascii") if algorithm else "unknown")
        switch_keys(k, h)

    conn.send_newkeys = send_newkeys  # type: ignore[method-assign]
