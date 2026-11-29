"""Read an upload body with a hard size cap (read-only helper for the upload routes).

``await request.body()`` buffers whatever the client sends before any limit is checked, so a
300 MB POST to a 16 MB route pinned ~750 MB of RAM (GAL-05, GCG-08). This refuses on the declared
Content-Length up front and stops reading the stream the moment it passes the cap.
"""
from __future__ import annotations

from fastapi import Request


class BodyTooLarge(ValueError):
    """The upload is bigger than the route allows (nothing past the cap was read)."""


async def read_capped(request: Request, limit: int, *, what: str = "upload") -> bytes:
    try:
        declared = int(request.headers.get("content-length") or -1)
    except ValueError:              # a garbled header: the streaming cap below still applies
        declared = -1
    if declared > limit:
        raise BodyTooLarge(f"{what} too large (max {limit} bytes)")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise BodyTooLarge(f"{what} too large (max {limit} bytes)")
        chunks.append(chunk)
    return b"".join(chunks)
