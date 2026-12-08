"""Keep credentials out of everything the server writes.

A log line is the one place a secret should never end up: it goes to a
console, a stack of ``docker logs``, and the bug report an operator
pastes into an issue. The rules here run on every record -- and on the
startup report, which re-dumps the config -- so a password, a bot token
or a proxy url with credentials in it cannot slip through inside an
exception message that nobody thought about when it was written.
"""

import logging
import os
import re
import threading
from typing import List, Set

REDACTED = "<redacted>"

# ``scheme://user:secret@host`` -> ``scheme://user:***@host``. The user
# stays: it says whose credential it is and is rarely the secret itself.
_URL_CREDENTIALS = re.compile(
    r"(?P<scheme>[a-z][a-z0-9+.-]*://)(?P<user>[^@/:\s]+):(?P<secret>[^@\s]+)@",
    re.IGNORECASE,
)

# A Telegram bot token: ``<bot id>:<35-character secret>``. It appears in
# urls, session names and library errors alike.
# No word boundary in front: the token is glued to "bot" in the API urls.
_BOT_TOKEN = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}")

# Shorter values are almost never a secret on their own -- and masking
# every occurrence of a four-letter password would eat ordinary words and
# make the log unreadable.
MIN_SECRET_LENGTH = 6

_lock = threading.Lock()
_literals: Set[str] = set()
# Longest first, so a secret that contains another is replaced whole.
_ordered: List[str] = []


def register_secret(value: object) -> None:
    """Remember a literal secret so it can be masked wherever it appears."""
    if not isinstance(value, str):
        return
    secret = value.strip()
    if len(secret) < MIN_SECRET_LENGTH:
        return
    with _lock:
        if secret in _literals:
            return
        _literals.add(secret)
        _ordered[:] = sorted(_literals, key=len, reverse=True)


def register_secrets(values: object) -> None:
    """Register each entry of a list, tolerating anything else.

    The config is duck-typed here and a test double answers every
    attribute with a mock, so a value that is not iterable is no reason to
    fail a boot.
    """
    if isinstance(values, str):
        register_secret(values)
        return
    try:
        entries = list(values)  # type: ignore[call-overload]
    except TypeError:
        return
    for value in entries:
        register_secret(value)


def forget_secrets() -> None:
    """Drop the registry; the tests use it, the server never does."""
    with _lock:
        _literals.clear()
        _ordered.clear()


def scrub(text: str) -> str:
    """Mask url credentials, bot tokens and registered secrets in ``text``."""
    if not text:
        return text
    scrubbed = _URL_CREDENTIALS.sub(
        lambda match: f"{match.group('scheme')}{match.group('user')}:***@", text
    )
    scrubbed = _BOT_TOKEN.sub(REDACTED, scrubbed)
    with _lock:
        literals = list(_ordered)
    for secret in literals:
        if secret in scrubbed:
            scrubbed = scrubbed.replace(secret, REDACTED)
    return scrubbed


class SecretFilter(logging.Filter):
    """Scrubs a record before it is queued or written.

    The message is rewritten in place -- ``args`` folded in first -- so the
    queued record carries nothing worth leaking, and a handler added later
    cannot undo it.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a broken format string is the formatter's problem
            return True
        scrubbed = scrub(message)
        if scrubbed != message:
            record.msg = scrubbed
            record.args = ()
        return True


class ScrubbingFormatter(logging.Formatter):
    """Formats a record and scrubs the result, traceback included.

    An exception message is written by whatever raised it, and libraries
    happily put a proxy url with its password in one. Scrubbing the
    formatted text covers the message, the traceback and everything a
    future handler might append.
    """

    def format(self, record: logging.LogRecord) -> str:
        return scrub(super().format(record))


def install_filter(handler: logging.Handler) -> None:
    """Attach the filter to a handler, once."""
    if not any(isinstance(existing, SecretFilter) for existing in handler.filters):
        handler.addFilter(SecretFilter())


def _values(mapping: object) -> List[object]:
    """The values of a mapping, or nothing when it is not one."""
    values = getattr(mapping, "values", None)
    if values is None:
        return []
    try:
        return list(values())
    except TypeError:
        return []


def register_config_secrets(config: object) -> None:
    """Register every credential the loaded config holds.

    Duck-typed on purpose: the redaction module stays free of the config
    classes, and a section that is not there is simply skipped.
    """
    telegram = getattr(config, "telegram", None)
    register_secret(getattr(telegram, "api_hash", None))
    bot = getattr(telegram, "bot", None)
    register_secret(getattr(bot, "token", None))

    discord = getattr(config, "discord", None)
    register_secrets(getattr(discord, "bot_tokens", None))

    app = getattr(config, "vulquantafs", None)
    register_secret(getattr(getattr(app, "jwt", None), "secret", None))
    encryption = getattr(app, "encryption", None)
    register_secret(getattr(encryption, "passphrase", None))
    passphrase_env = getattr(encryption, "passphrase_env", None)
    if isinstance(passphrase_env, str) and passphrase_env:
        register_secret(os.environ.get(passphrase_env))
    passphrase_file = getattr(encryption, "passphrase_file", None)
    if isinstance(passphrase_file, str) and passphrase_file:
        try:
            with open(passphrase_file, "r") as file:
                register_secret(file.read())
        except OSError:
            pass
    for user in _values(getattr(app, "users", None)):
        register_secret(getattr(user, "password", None))

    # Metadata stores hold a git access token; the mirror list repeats them.
    for filesystem in _values(getattr(config, "filesystems", None)):
        for entry in [getattr(filesystem, "metadata", None)] + list(
            getattr(filesystem, "metadata_mirrors", None) or []
        ):
            for repo_name in ("github_repo", "gitlab_repo"):
                repo = getattr(entry, repo_name, None)
                register_secret(getattr(repo, "access_token", None))

    network = getattr(config, "network", None)
    for proxy in _values(getattr(network, "configured", None)):
        register_secret(getattr(proxy, "password", None))
