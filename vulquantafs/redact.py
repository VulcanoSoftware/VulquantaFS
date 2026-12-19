"""One place that decides what is secret, and removes it.

Everything that shows configuration (the startup report, diagnostics) goes
through :func:`redact_config` and :func:`mask_text`; no field is hidden by
hand somewhere else.  A value is masked when its *key* looks sensitive
(tokens, passwords, secrets, keys, credentials, ...), and every secret value
found that way is additionally scrubbed from any text that is printed, so a
secret that turns up inside a URL or a message is caught as well.
"""

from __future__ import annotations

import dataclasses
import enum
import re
from typing import Any, Iterable, List, Mapping, Set

MASK = "***"
_SENSITIVE_KEY = re.compile(
    r"token|password|passwd|passphrase|secret|api_hash|credential|private_?key|"
    r"authorization|auth_key|signing|session_string|^key$|_key$|username|user_name",
    re.IGNORECASE,
)
# Identifiers that merely *look* sensitive: public file names/paths.
_SAFE_KEY = re.compile(
    r"(_file|_dir|_path|^path|^file_path|^master_salt_file|key_file)$|^store_key$|"
    r"^max_key|^key_",
    re.IGNORECASE,
)
_URL_USERINFO = re.compile(
    # Everything up to the LAST "@" of the authority: a password may hold "@".
    r"(?P<scheme>[a-z][a-z0-9+.\-]*://)[^/?#\s]*@",
    re.IGNORECASE,
)
_MIN_SECRET_LEN = 4


def is_sensitive_key(key: Any) -> bool:
    name = str(key)
    return bool(_SENSITIVE_KEY.search(name)) and not _SAFE_KEY.search(name)


def to_plain(obj: Any) -> Any:
    """Dataclasses, enums and containers as plain dicts, lists and scalars."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_plain(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, enum.Enum):
        return obj.value
    if isinstance(obj, Mapping):
        return {str(k): to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [to_plain(v) for v in obj]
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    return str(obj)


def _walk(node: Any, key: str, secrets: Set[str]) -> Any:
    if isinstance(node, dict):
        return {k: _walk(v, k, secrets) for k, v in node.items()}
    if isinstance(node, list):
        return [_walk(v, key, secrets) for v in node]
    if node is None or isinstance(node, bool):
        return node
    if is_sensitive_key(key):
        text = str(node)
        if len(text) >= _MIN_SECRET_LEN:
            secrets.add(text)
        return MASK
    return node


def redact_config(config: Any) -> tuple[dict, List[str]]:
    """``(redacted plain dict, secret values found)`` for any config object."""
    secrets: Set[str] = set()
    plain = to_plain(config)
    return _walk(plain, "", secrets), sorted(secrets, key=len, reverse=True)


def mask_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Hide URL credentials and every known secret value inside ``text``."""
    text = _URL_USERINFO.sub(lambda m: m.group("scheme") + MASK + "@", text)
    for secret in secrets:
        if secret:
            text = text.replace(secret, MASK)
    return text
