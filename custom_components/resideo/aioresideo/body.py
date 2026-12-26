"""Reading a response body without trusting its size."""

from __future__ import annotations

import codecs

import aiohttp

from .exceptions import ResideoConnectionError

# The largest body read into memory. The account graph and a thermostat's full state are tens
# of kilobytes; this is far above them, and far below what a small Home Assistant machine has.
MAX_BODY_BYTES = 8 * 1024 * 1024


async def read_text(resp: aiohttp.ClientResponse) -> str:
    """The body as text, given up on once it passes ``MAX_BODY_BYTES``.

    ``resp.text()`` reads whatever is sent, and the only bound on it is the request's timeout,
    which limits time and not size. A body that large is no answer from this API, so it is
    reported the way a broken connection is.
    """
    declared = resp.content_length
    if declared is not None and declared > MAX_BODY_BYTES:
        raise ResideoConnectionError(f"response body too large ({declared} bytes declared)")
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise ResideoConnectionError(f"response body too large (over {MAX_BODY_BYTES} bytes)")
        chunks.append(chunk)
    return b"".join(chunks).decode(_charset(resp), errors="replace")


def _charset(resp: aiohttp.ClientResponse) -> str:
    """The charset the response names, or UTF-8 when it names none that exists.

    Not ``resp.get_encoding()``: for a body that isn't declared JSON it guesses from the bytes
    ``resp.read()`` keeps, and raises ``RuntimeError`` here, where nothing has called that.
    """
    try:
        return codecs.lookup(resp.charset or "utf-8").name
    except (LookupError, ValueError):
        return "utf-8"
