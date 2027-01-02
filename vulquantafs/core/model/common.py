from vulquantafs.errors import InvalidName


def validate_name(name: str) -> None:
    if not name or name.startswith("-") or "/" in name:
        raise InvalidName(name)


def validate_new_name(name: str) -> None:
    """For what is about to be stored. Stricter than :func:`validate_name`,
    which also sees the names that are stored already."""
    validate_name(name)
    try:
        # An SFTP client can send a name that is not UTF-8. The metadata is,
        # so it could never be written again.
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidName(name) from None
    if name in (".", ".."):
        raise InvalidName(name)
