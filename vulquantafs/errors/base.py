import struct
from http import HTTPStatus
from typing import Iterable, Optional

from .error_code import ErrorCode

# Errors that say one request can never work, not that a store is down: an
# id the protocol cannot encode, a malformed reply, a wrong type.
DATA_ERRORS = (
    ArithmeticError,
    LookupError,
    TypeError,
    ValueError,
    UnicodeError,
    struct.error,
)


class TechnicalError(Exception):
    def __init__(
        self,
        message: str,
        cause: Optional[str] = None,
        http_error: HTTPStatus = HTTPStatus.INTERNAL_SERVER_ERROR,
    ):
        super().__init__(message)
        self.cause = cause
        self.http_error = http_error


class PendingCommitError(TechnicalError):
    """The content is stored and the name is in the tree; only the commit
    that makes the reference durable is still running.

    The reference is live for every reader in this process, so a caller
    whose write already landed must not answer a failure: a client retries
    a failure, finds the name it just wrote, and asks whether to overwrite
    it -- and the retransmission appends a second version of the same
    bytes. Only the code that has something left to wait for (a copy whose
    rollback depends on the commit) treats this as an error.
    """


class RpcTimeoutError(TechnicalError):
    """A call into a store stayed silent past its deadline.

    Unlike any other technical failure the store never answered at all,
    so there is nothing worth negotiating: retry loops must stop and let
    the failure travel straight to the failover logic.
    """


class TemporaryError(TechnicalError):
    """No store that may have the answer can be reached right now; the same
    question may well be answered a moment later."""


class BusinessError(TechnicalError):
    def __init__(
        self,
        message: str,
        code: ErrorCode,
        cause: Optional[str] = None,
        http_error: HTTPStatus = HTTPStatus.BAD_REQUEST,
    ):
        super().__init__(message, cause, http_error)
        self.code = code


class AggregatedError(Exception):
    def __init__(self, errors: Iterable[Exception]):
        super().__init__("\n".join(str(e) for e in errors))


class LocalReadError(OSError):
    """A file on this machine cannot be read. That says nothing about a store,
    unlike the ``OSError`` of a connection."""


def is_unreachable(ex: BaseException) -> bool:
    """Whether ``ex`` says that the store gave no answer at all.

    Narrower than :func:`is_store_outage`: a timeout or a broken connection,
    not a refusal. What was asked for may well exist, so it must never be
    reported as missing on the strength of such an error.
    """
    seen: set = set()
    current: Optional[BaseException] = ex
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, LocalReadError):
            return False
        if isinstance(current, (RpcTimeoutError, OSError, EOFError)):
            # OSError covers TimeoutError and ConnectionError.
            return True
        current = current.__cause__ or current.__context__
    return False


def is_store_outage(ex: BaseException) -> bool:
    """Whether ``ex`` says the store is unreachable, not that a request failed.

    The read path marks a store dead -- taking it away from every file for
    the next minute -- on any exception today. A request that could not
    even be built says nothing about the store's health, though: one
    message id the protocol cannot encode used to disable the primary for
    a minute, and every file read in that minute came back as an empty
    file.
    """
    seen: set = set()
    current: Optional[BaseException] = ex
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, DATA_ERRORS):
            return False
        current = current.__cause__ or current.__context__
    return True
