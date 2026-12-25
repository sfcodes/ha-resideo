"""Reading a response body without trusting its size."""

from __future__ import annotations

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
    return b"".join(chunks).decode(resp.get_encoding(), errors="replace")
