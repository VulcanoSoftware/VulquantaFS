"""Everything outside the server: Telegram, Discord, GitHub and GitLab, faked.

Runs in the test process and is reached over HTTP, so what a store accepted
is still there after the server was killed, as it is for the real ones. A
:class:`Service` can be made slow, unreliable or unreachable while transfers
are running.
"""

import asyncio
import json
import random
import threading
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple
from urllib.parse import unquote

from aiohttp import web

from tests.system.fake_github import FakeGithub
from tests.system.fake_gitlab import FakeGitlab, FakeTokens

DOWN_REFUSES = "refuses"  # the connection breaks at once
# GitLab answers, but its storage does not: an error after a while.
DOWN_STORAGE = "storage"
DOWN_SILENT = "silent"  # nothing is answered: what a blocked network does


@dataclass
class Service:
    """How one outside service behaves right now."""

    delay: Tuple[float, float] = (0.0, 0.0)
    # Share of the requests that break off without an answer.
    flaky: float = 0.0
    down: Optional[str] = None
    # Share of the requests refused for being too many.
    limited: float = 0.0
    requests: Counter = field(default_factory=Counter)
    broken: int = 0


@dataclass
class Message:
    text: str = ""
    document: Optional[bytes] = None
    name: str = ""


@dataclass
class Channel:
    next_id: int
    messages: Dict[int, Message] = field(default_factory=dict)
    pinned: Optional[int] = None


class World:
    def __init__(self, seed: int = 0) -> None:
        self.repos = {"me/tree": FakeGithub(), "me/document": FakeGithub()}
        self.projects = {"me/tree": FakeGitlab(), "me/document": FakeGitlab()}
        self.tokens = FakeTokens()
        self.tokens.add("x")  # what the servers use when a test names no other
        # Telegram counts, Discord hands out 19-digit snowflakes.
        self.channels = {
            "tg:-1001": Channel(next_id=1),
            "dc:2002": Channel(next_id=1_200_000_000_000_000_000),
        }
        self.telegram = Service()
        self.discord = Service()
        self.github = Service()
        self.gitlab = Service()
        self.url = ""
        self._random = random.Random(seed)
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    # -- running -----------------------------------------------------------

    def __enter__(self) -> "World":
        self._thread.start()
        assert self._ready.wait(10), "the fake services did not start"
        return self

    def __exit__(self, *_: object) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        app = web.Application(client_max_size=1 << 30)
        app.router.add_route("*", "/repos/{tail:.*}", self._on_github)
        app.router.add_route("*", "/api/v4/projects/{tail:.*}", self._on_gitlab)
        app.router.add_route(
            "*", "/api/v4/personal_access_tokens/{path:.*}", self._on_tokens
        )
        app.router.add_post("/store/{key}/{op}", self._on_store)
        runner = web.AppRunner(app, access_log=None)
        self._loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, "127.0.0.1", 0, backlog=1024)
        self._loop.run_until_complete(site.start())
        port = runner.addresses[0][1]
        self.url = f"http://127.0.0.1:{port}"
        self._ready.set()
        self._loop.run_forever()
        self._loop.run_until_complete(runner.cleanup())
        for task in asyncio.all_tasks(self._loop):
            task.cancel()
        self._loop.close()

    # -- behaviour ---------------------------------------------------------

    async def _suffer(self, service: Service, what: str, request) -> None:
        """Apply the service's current mood; may end the connection."""
        service.requests[what] += 1
        low, high = service.delay
        if high:
            await asyncio.sleep(self._random.uniform(low, high))
        while service.down == DOWN_SILENT:
            await asyncio.sleep(0.05)
        if service.down or self._random.random() < service.flaky:
            service.broken += 1
            if request.transport is not None:
                request.transport.abort()
            raise asyncio.CancelledError

    async def _on_github(self, request: web.Request) -> web.Response:
        body = await request.read()
        await self._suffer(self.github, request.method, request)
        repo = self.repos["/".join(request.path.split("/")[2:4])]
        status, answer = await asyncio.to_thread(
            repo.handle, request.method, request.path_qs, body, self.url
        )
        return web.json_response(answer, status=status)

    async def _on_gitlab(self, request: web.Request) -> web.Response:
        body = await request.read()
        service = self.gitlab
        if service.down == DOWN_STORAGE:
            service.broken += 1
            await asyncio.sleep(0.5)
            error = {"message": "4:Stream removed (Deadline Exceeded)"}
            return web.json_response(error, status=500)
        await self._suffer(service, request.method, request)
        if self._random.random() < service.limited:
            service.broken += 1
            return web.json_response(
                {"message": "429 Too Many Requests"},
                status=429,
                headers={"Retry-After": "1"},
            )
        token = request.headers.get("PRIVATE-TOKEN", "")
        if problem := await asyncio.to_thread(self.tokens.refuse, token):
            return web.json_response(problem, status=401)
        # The project and every path in it are one quoted segment each.
        project, slash, rest = request.path_qs.split("/", 4)[4].partition("/")
        status, answer, headers = await asyncio.to_thread(
            self.projects[unquote(project)].handle, request.method, slash + rest, body
        )
        if status == 204:
            return web.Response(status=204)
        return web.json_response(answer, status=status, headers=headers)

    async def _on_tokens(self, request: web.Request) -> web.Response:
        body = await request.read()
        await self._suffer(self.gitlab, "token", request)
        try:
            status, answer, _ = await asyncio.to_thread(
                self.tokens.handle,
                request.method,
                request.match_info["path"],
                request.headers.get("PRIVATE-TOKEN", ""),
                body,
            )
        except ConnectionError:  # a test wants this request to go unanswered
            if request.transport is not None:
                request.transport.abort()
            raise asyncio.CancelledError from None
        return web.json_response(answer, status=status)

    async def _on_store(self, request: web.Request) -> web.Response:
        key, op = request.match_info["key"], request.match_info["op"]
        service = self.telegram if key.startswith("tg:") else self.discord
        body = await request.read()
        args = json.loads(request.headers.get("X-Args", "{}"))
        await self._suffer(service, op, request)
        answer = getattr(self, f"_op_{op}")(self.channels[key], args, body)
        if isinstance(answer, bytes):
            return web.Response(body=answer)
        return web.json_response(answer)

    # -- store operations --------------------------------------------------

    def _op_send(self, channel: Channel, args: Dict[str, Any], body: bytes) -> int:
        """A new message: a document, or a text when there is none."""
        message_id = channel.next_id
        channel.next_id += 1
        channel.messages[message_id] = Message(
            args.get("text", ""), body if "name" in args else None, args.get("name", "")
        )
        return message_id

    def _op_edit(self, channel: Channel, args: Dict[str, Any], body: bytes) -> bool:
        message = channel.messages.get(args["id"])
        if message is None:
            return False
        if "name" in args:
            message.document, message.name = body, args["name"]
        else:
            message.text = args["text"]
        return True

    def _op_get(self, channel: Channel, args: Dict[str, Any], _: bytes) -> list:
        found = []
        for message_id in args["ids"]:
            m = channel.messages.get(message_id)
            size = len(m.document) if m and m.document is not None else None
            found.append(m and {"text": m.text, "size": size})
        return found

    def _op_search(self, channel: Channel, args: Dict[str, Any], _: bytes) -> list:
        return [i for i, m in channel.messages.items() if args["text"] in m.text]

    def _op_read(self, channel: Channel, args: Dict[str, Any], _: bytes):
        m = channel.messages.get(args["id"])
        if m is None or m.document is None:
            return None
        return m.document[args["begin"] : args["end"] + 1]

    def _op_copy(self, channel: Channel, args: Dict[str, Any], _: bytes) -> list:
        source = self.channels[args["source"]]
        copies = []
        for message_id in args["ids"]:
            m = source.messages[message_id]
            copies.append(channel.next_id)
            channel.messages[channel.next_id] = Message(m.text, m.document, m.name)
            channel.next_id += 1
        return copies

    def _op_delete(self, channel: Channel, args: Dict[str, Any], _: bytes) -> bool:
        for message_id in args["ids"]:
            channel.messages.pop(message_id, None)
        return True

    def _op_pin(self, channel: Channel, args: Dict[str, Any], _: bytes) -> bool:
        channel.pinned = args["id"]
        return True

    def _op_pinned(self, channel: Channel, _: Dict[str, Any], __: bytes):
        return channel.pinned
