"""ASGI routing helpers matching Forgejo's path cleanup behavior."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from starlette.types import Receive, Scope, Send


def sanitize_raw_path(raw_path: bytes) -> bytes:
    """Trim trailing slashes and collapse repeated literal slashes.

    Percent-encoded slashes are deliberately not separators: Forgejo routes on
    its escaped path and uses ``RawPath`` to keep encoded tag slashes intact.
    """
    if not raw_path:
        return raw_path

    # Trimming all trailing slashes can otherwise turn the root path into an
    # empty path. Forgejo keeps `/` (and collapses `//` to `/`) intact.
    trimmed = raw_path.rstrip(b"/")
    if not trimmed:
        return b"/" if raw_path.startswith(b"/") else b""

    sanitized = bytearray()
    previous_slash = False
    for byte in trimmed:
        if byte == ord("/"):
            if previous_slash:
                continue
            previous_slash = True
        else:
            previous_slash = False
        sanitized.append(byte)
    return bytes(sanitized)


def _is_release_scope(scope: Scope) -> bool:
    """Whether this scope belongs to the release proxy routes."""
    cleaned = sanitize_raw_path(scope.get("path", "").encode("utf-8"))
    return cleaned.startswith(b"/gitea/releases/")


class StripSlashesMiddleware:
    """Normalize release paths before Starlette performs route matching.

    ASGI exposes both a decoded ``path`` and the original escaped ``raw_path``.
    Both must be normalized for release routes: Starlette routes on the former,
    while the release proxy uses the latter to preserve the caller's exact
    escaped tag spelling. Other routes retain their existing path semantics.
    """

    def __init__(
        self,
        app: Callable[[Scope, Receive, Send], Awaitable[None]],
    ) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"} and _is_release_scope(scope):
            raw_path = scope.get("raw_path")
            if raw_path is not None:
                # Starlette's TestClient includes the query in raw_path in some
                # versions. Uvicorn's ASGI raw_path contains only the path.
                path, separator, query = raw_path.partition(b"?")
                cleaned = sanitize_raw_path(path)
                if cleaned != path:
                    scope["raw_path"] = cleaned + separator + query
            else:
                # Without RawPath the decoded path is the only information
                # available. Normalize it and let release forwarding quote it.
                path = scope["path"]
                cleaned_path = sanitize_raw_path(path.encode("utf-8")).decode("utf-8")
                if cleaned_path != path:
                    scope["path"] = cleaned_path
                    scope["raw_path"] = cleaned_path.encode("utf-8")
            cleaned_path = sanitize_raw_path(scope["path"].encode("utf-8")).decode(
                "utf-8"
            )
            if cleaned_path != scope["path"]:
                scope["path"] = cleaned_path
        await self.app(scope, receive, send)
