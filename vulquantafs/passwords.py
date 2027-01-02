"""Passwords of the ``users`` in the config: Argon2id hashes, or (older
configs) the plain text.

Run as ``python -m vulquantafs.passwords`` to make a hash for the config file.
"""

import argparse
import base64
import getpass
import hashlib
import hmac
import logging
import re
import secrets
import sys
from typing import Dict, List, Mapping, Optional, Protocol

import yaml
from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import InvalidHashError, VerificationError

# The second recommendation of RFC 9106: 64 MiB, three passes, four lanes.
TIME_COST = 3
MEMORY_COST_MIB = 64
PARALLELISM = 4

logger = logging.getLogger(__name__)

_HASH = re.compile(r"\$argon2(?:id|i|d)\$")
_hasher = PasswordHasher(
    time_cost=TIME_COST,
    memory_cost=MEMORY_COST_MIB * 1024,
    parallelism=PARALLELISM,
)


class _HasPassword(Protocol):
    password: str


def is_hash(stored: object) -> bool:
    return isinstance(stored, str) and _HASH.match(stored) is not None


def check_hash(stored: str) -> None:
    """Raise ``ValueError`` for a hash no password can ever match."""
    try:
        parameters = extract_parameters(stored)
        salt, digest = map(_decode, stored.split("$")[-2:])
    except (InvalidHashError, ValueError):
        raise ValueError("is not a complete Argon2 hash") from None
    if parameters.type is not Type.ID:
        raise ValueError("is an Argon2 hash of another kind than Argon2id")
    # The smallest values the algorithm itself accepts.
    if (
        len(salt) < 8
        or len(digest) < 4
        or parameters.version not in (16, 19)
        or parameters.time_cost < 1
        or parameters.parallelism < 1
        or parameters.memory_cost < 8 * parameters.parallelism
    ):
        raise ValueError("is not a usable Argon2 hash")


def _decode(text: str) -> bytes:
    """Base64 as Argon2 reads it: without padding, and in one spelling only."""
    data = base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
    if base64.b64encode(data).decode().rstrip("=") != text:
        raise ValueError("not the base64 of Argon2")
    return data


def hash_password(password: str, hasher: PasswordHasher = _hasher) -> str:
    """The text for the config: parameters, a random salt and the hash."""
    return hasher.hash(password)


# WebDAV sends the password with every single request, and Argon2 is slow on
# purpose. So a password that was right is recognised the next time, by a tag
# with a key that exists in this process only and is worth nothing outside it.
_TAG_KEY = secrets.token_bytes(32)
_known_good: Dict[str, bytes] = {}


def _tag(stored: str, password: str) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8", "surrogatepass"),
        salt=_TAG_KEY + stored.encode(),
        n=2**8,
        r=8,
        p=1,
    )


def _is_known_good(stored: str, password: str) -> bool:
    known = _known_good.get(stored)
    return known is not None and hmac.compare_digest(known, _tag(stored, password))


def verify(stored: object, password: str) -> bool:
    """Whether ``password`` is the one in the config."""
    if not isinstance(stored, str):
        return False  # an unquoted number in the YAML: has never matched
    if not is_hash(stored):
        return hmac.compare_digest(
            stored.encode("utf-8", "surrogatepass"),
            password.encode("utf-8", "surrogatepass"),
        )
    if _is_known_good(stored, password):
        return True
    try:
        _hasher.verify(stored, password)
    except (VerificationError, InvalidHashError, UnicodeEncodeError):
        return False
    _known_good[stored] = _tag(stored, password)
    return True


_decoy: Optional[str] = None


def verify_user(
    users: Mapping[str, _HasPassword], username: str, password: str
) -> bool:
    """:func:`verify` for a name that may not exist, which takes as long."""
    global _decoy
    user = users.get(username)
    if user is not None:
        return verify(user.password, password)
    if any(is_hash(other.password) for other in users.values()):
        if _decoy is None:
            _decoy = hash_password(secrets.token_urlsafe())
        verify(_decoy, password)
    return False


def is_slow(users: Mapping[str, _HasPassword], username: str, password: str) -> bool:
    """Whether :func:`verify_user` has to calculate an Argon2 hash."""
    user = users.get(username)
    if user is None:
        return any(is_hash(other.password) for other in users.values())
    return is_hash(user.password) and not _is_known_good(user.password, password)


def plaintext_users(users: Mapping[str, _HasPassword]) -> List[str]:
    return [name for name, user in users.items() if not is_hash(user.password)]


def warn_about_plaintext(users: Mapping[str, _HasPassword]) -> None:
    """At startup. Names the users, never the passwords."""
    unusable = [n for n, u in users.items() if not isinstance(u.password, str)]
    if unusable:
        logger.warning(
            "%s cannot log in: YAML does not read the password in the config as "
            "text. Put it between quotes.",
            ", ".join(repr(name) for name in unusable),
        )
    if names := [n for n in plaintext_users(users) if n not in unusable]:
        logger.warning(
            "The config holds the password of %s as plain text. That keeps "
            "working, but whoever reads the config can log in. Replace it with "
            "an Argon2id hash: 'python -m vulquantafs.passwords --from-config' "
            "shows the new lines, and the config generator makes them too.",
            ", ".join(repr(name) for name in names),
        )


def _ask() -> str:
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass("Password: ")
    if getpass.getpass("Once more: ") != password:
        raise SystemExit("The passwords differ.")
    return password


def _yaml_key(name: str) -> str:
    """Quoted where YAML would read something else, such as ``on`` as true."""
    flow = yaml.safe_dump(
        [name], default_flow_style=True, width=float("inf"), allow_unicode=True
    )
    return flow.strip()[1:-1]


def main(arguments: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m vulquantafs.passwords",
        description="Make an Argon2id hash of a password, for 'password' of a "
        "user in config.yaml. Asks for the password, or reads it from standard "
        "input.",
    )
    parser.add_argument(
        "--from-config",
        action="store_true",
        help="show the new line for every user whose password is plain text in "
        "the current config; changes nothing",
    )
    parser.add_argument("--time-cost", type=int, default=TIME_COST)
    parser.add_argument("--memory-mib", type=int, default=MEMORY_COST_MIB)
    parser.add_argument("--parallelism", type=int, default=PARALLELISM)
    options = parser.parse_args(arguments)
    hasher = PasswordHasher(
        time_cost=options.time_cost,
        memory_cost=options.memory_mib * 1024,
        parallelism=options.parallelism,
    )
    out = sys.stdout.write
    if not options.from_config:
        password = _ask()
        if not password:
            raise SystemExit("The password is empty.")
        out(f"password: '{hash_password(password, hasher)}'\n")
        return

    from vulquantafs.config import get_config

    users = get_config().vulquantafs.users
    names = plaintext_users(users)
    if not names:
        out("Every password in the config is an Argon2id hash already.\n")
        return
    out("Replace the password lines of these users in config.yaml:\n")
    for name in names:
        password = users[name].password
        key = _yaml_key(name)
        if isinstance(password, str) and password:
            out(f"\n{key}:\n  password: '{hash_password(password, hasher)}'\n")
        else:
            out(f"\n{key}: has no usable password; choose one\n")


if __name__ == "__main__":
    main()
