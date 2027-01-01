"""An HTTP client that gives up after a silence, as FileZilla does."""

import asyncio
import contextlib
from typing import Dict

FILEZILLA = "FileZilla/3.71.0"


async def ask(
    port: int,
    method: str = "GET",
    path: str = "/f",
    agent: str = FILEZILLA,
    body: bytes = b"",
    silence: float = 20,
    headers: Dict[str, str] | None = None,
) -> tuple[int, bytes, int]:
    """Status, body and the number of interim responses, or a ``TimeoutError``
    after ``silence`` seconds without a byte."""
    lines = {
        "Host": "x",
        "User-Agent": agent,
        "Content-Length": str(len(body)),
        **(headers or {}),
    }
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        "\r\n".join(
            [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in lines.items())]
        ).encode()
        + b"\r\n\r\n"
        + body
    )
    interim = 0
    try:
        while True:
            async with asyncio.timeout(silence):
                head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
            status = int(head.split()[1])
            if status != 100:
                break
            interim += 1
        described = dict(line.split(": ", 1) for line in head.split("\r\n")[1:] if line)
        data = b""
        while missing := int(described.get("content-length", 0)) - len(data):
            async with asyncio.timeout(silence):
                chunk = await reader.read(missing)
            if not chunk:
                raise asyncio.IncompleteReadError(data, len(data) + missing)
            data += chunk
        return status, data, interim
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
