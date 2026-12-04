"""Keep credentials out of logs and bug reports."""

import re
from typing import Any

REDACTED = "<redacted>"

# What counts as a secret by key name; the config generator's redact.ts
# mirrors this list. ``passphrase_env`` stays readable: it names where the
# secret lives, it is not the secret itself.
SECRET_KEYS = frozenset(
    {
        "access_token",
        "api_hash",
        "bot_token",
        "bot_tokens",
        "passphrase",
        "password",
        "secret",
        "session_string",
        "token",
        "tokens",
    }
)

# The userinfo of any url, up to the last "@" before the path starts, so a
# password that itself holds an unencoded "@" is masked as a whole.
_URL_USERINFO = re.compile(r"([a-z][a-z0-9+.-]*://)([^/\s'\"]+)@", re.IGNORECASE)


def redact_text(text: str) -> str:
    """Mask the password in every ``scheme://user:password@host`` inside
    ``text``. Userinfo without a ``:`` is masked entirely: it is usually a
    token."""

    def mask(match: "re.Match[str]") -> str:
        user, separator, _ = match.group(2).partition(":")
        userinfo = f"{user}:{REDACTED}" if separator else REDACTED
        return f"{match.group(1)}{userinfo}@"

    return _URL_USERINFO.sub(mask, text)


def _mask_all(value: Any) -> Any:
    """Everything below a secret key is a secret."""
    if isinstance(value, dict):
        return {key: _mask_all(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_mask_all(item) for item in value]
    if value is None or value == "":
        return value
    return REDACTED


def redact_secrets(node: Any) -> Any:
    """A copy of a parsed config with every credential masked."""
    if isinstance(node, dict):
        return {
            key: (_mask_all(value) if key in SECRET_KEYS else redact_secrets(value))
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [redact_secrets(item) for item in node]
    if isinstance(node, str):
        return redact_text(node)
    return node
