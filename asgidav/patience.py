"""Keep a client waiting for its answer, instead of losing it.

Clients drop a transfer that is silent for some time -- FileZilla after 20
seconds -- while a store can need longer: for the last megabytes of a big
upload over a slow uplink, or when the connection to it is away for a while.

HTTP has an answer for that: any number of interim ``1xx`` responses may go
before the real one (RFC 9110, 15.2). ``100 Continue`` is the one that every
client skips, whether it asked for it or not. Two things limit it: some
clients accept only a few, and it is no longer possible once the real answer
began. That one is therefore held back until its first bytes are there.
"""

import asyncio
import logging
import re
import time
from typing import Any, Awaitable, Callable, MutableMapping, Optional

logger = logging.getLogger(__name__)

Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]

# The key in ``scope["extensions"]`` of a function that sends one interim
# response; the HTTP server has to provide it.
INTERIM = "vulquantafs.interim"

# Silence before the first interim response, and between two of them. Below
# 20 seconds, with some room for what is still in the buffers in between.
FIRST_AFTER_S = 10.0
NEXT_AFTER_S = 15.0
CHECK_S = 0.5
# Waiting this long for bytes means that the client sent them just now.
FRESH_AFTER_S = 0.05
# Go's HTTP client gave up at the sixth for a long time, FileZilla does at the
# tenth.
FEW, MANY = 5, 9
# How long a download that found no store waits for one, and how often it looks.
RETRY_FOR_S = {FEW: 60.0, MANY: 120.0}
RETRY_EVERY_S = 3.0


# What a reverse proxy adds. Several take the first interim response for the
# answer, whatever the client behind them can do.
PROXY_HEADERS = {b"forwarded", b"via", b"x-forwarded-for", b"x-real-ip"}


def interim_allowance(scope: MutableMapping[str, Any]) -> int:
    """How many interim responses the client of this request takes for it.

    None for HTTP/1.0, which does not have them, nor through a proxy. FileZilla takes the first one for the answer before 3.70.6 (libfilezilla
    0.56), so it gets none there."""
    headers = dict(scope["headers"])
    if scope["http_version"] == "1.0" or not PROXY_HEADERS.isdisjoint(headers):
        return 0
    user_agent = headers.get(b"user-agent", b"").decode("latin-1")
    if not (name := re.search(r"filezilla(?:/(\d+)\.(\d+)\.(\d+))?", user_agent, re.I)):
        return FEW
    if name[1] is None or tuple(map(int, name.groups())) < (3, 70, 6):
        return 0
    return MANY


class Patience:
    """ASGI middleware. ``passing`` tells the errors that waiting may solve."""

    def __init__(self, app: Any, passing: Callable[[Exception], bool]) -> None:
        self._app = app
        self._passing = passing

    async def __call__(
        self, scope: MutableMapping[str, Any], receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        await _Exchange(self._app, self._passing, scope, receive, send).run()


class _Exchange:
    def __init__(self, app, passing, scope, receive: Receive, send: Send) -> None:
        self._app, self._passing, self._scope = app, passing, scope
        self._receive, self._send = receive, send
        self._interim: Optional[Callable[[], bool]] = (
            scope.get("extensions") or {}
        ).get(INTERIM)
        self._allowance = interim_allowance(scope) if self._interim else 0
        self._used = 0
        # Nobody reads the body of a request that has none.
        headers = dict(scope["headers"])
        self._body_complete = (
            b"transfer-encoding" not in headers
            and headers.get(b"content-length", b"0") == b"0"
        )
        self._quiet_since = time.monotonic()
        self._wait = FIRST_AFTER_S
        self._start: Optional[Message] = None
        self._answered = False

    async def receive(self) -> Message:
        asked = time.monotonic()
        message = await self._receive()
        if message["type"] == "http.request":
            # Bytes that were there already say nothing: megabytes can wait in
            # the buffers in between, long after the client sent the last one.
            if message.get("body") and time.monotonic() - asked > FRESH_AFTER_S:
                self._quiet_since, self._wait = time.monotonic(), FIRST_AFTER_S
            if not message.get("more_body"):
                self._body_complete = True
        return message

    async def send(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            self._start = message
            return
        if self._start is not None:
            start, self._start = self._start, None
            self._answered = True
            await self._send(start)
        await self._send(message)

    async def _reassure(self) -> None:
        while not self._answered:
            await asyncio.sleep(CHECK_S)
            if (
                self._answered
                or self._interim is None
                or time.monotonic() - self._quiet_since < self._wait
            ):
                continue
            # The end of an upload needs them most: most stay for that.
            left = self._allowance - self._used
            if left <= (0 if self._body_complete else self._allowance * 2 // 3):
                continue
            if self._interim():
                self._used += 1
            self._quiet_since, self._wait = time.monotonic(), NEXT_AFTER_S

    async def _client_left(self) -> bool:
        """Wait before the next try, unless the client leaves."""
        try:
            async with asyncio.timeout(RETRY_EVERY_S):
                while (await self.receive())["type"] != "http.disconnect":
                    pass
                return True
        except TimeoutError:
            return False

    async def run(self) -> None:
        reassuring = asyncio.create_task(self._reassure()) if self._allowance else None
        try:
            await self._answer()
        finally:
            if reassuring is not None:
                reassuring.cancel()

    async def _answer(self) -> None:
        # A download can start over as long as nothing of it was sent. An
        # upload cannot: its bytes are gone.
        repeatable = self._scope["method"] in ("GET", "HEAD")
        ends = time.monotonic() + RETRY_FOR_S.get(self._allowance, 0.0)
        while True:
            try:
                await self._app(self._scope, self.receive, self.send)
                return
            except Exception as ex:
                error = _single(ex)
                if self._answered or not repeatable or not self._passing(error):
                    raise
                reason = str(error) or type(error).__name__
            self._start = None
            if time.monotonic() + RETRY_EVERY_S >= ends:
                logger.warning("%s: %s", self._scope["path"], reason)
                await self._unavailable()
                return
            logger.info("%s: %s; trying again", self._scope["path"], reason)
            if await self._client_left():
                return

    async def _unavailable(self) -> None:
        body = b"No store that has this file can be reached right now."
        await self.send(
            {
                "type": "http.response.start",
                "status": 503,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await self.send({"type": "http.response.body", "body": body})


def _single(ex: Exception) -> Exception:
    """The error itself, when a task group wrapped it."""
    while isinstance(ex, ExceptionGroup) and len(ex.exceptions) == 1:
        ex = ex.exceptions[0]
    return ex
