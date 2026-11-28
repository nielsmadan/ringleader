from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from http import HTTPStatus

from . import remote_http
from .remote_cache import retry_after
from .remote_types import Diagnostic, JsonGet


class KeyHttpError(Exception):
    def __init__(self, diagnostic: Diagnostic) -> None:
        self.diagnostic = diagnostic
        super().__init__(diagnostic.message)


def get_json(
    url: str, key: str, *, name: str, transport: JsonGet, clock: Callable[[], datetime]
) -> bytes:
    """One bearer-key GET; any failure becomes a fixed diagnostic that never carries the key."""
    try:
        reply = transport(
            url,
            {"Authorization": f"Bearer {key}", "Accept": "application/json"},
            deadline=time.monotonic() + remote_http.HTTP_SECONDS,
        )
    except remote_http.RemoteHttpError as exc:
        raise KeyHttpError(Diagnostic(exc.code, str(exc))) from None
    if reply.status == HTTPStatus.OK:
        return reply.body
    retry_at = retry_after(reply.status, reply.headers, now=clock())
    if reply.status == HTTPStatus.UNAUTHORIZED:
        diagnostic = Diagnostic("auth_denied", f"{name} rejected the key.")
    elif reply.status == HTTPStatus.FORBIDDEN:
        diagnostic = Diagnostic("scope_denied", f"{name} denied usage access for this key.")
    elif reply.status == HTTPStatus.TOO_MANY_REQUESTS:
        diagnostic = Diagnostic("rate_limited", f"{name} rate limited the request.", retry_at)
    elif reply.status == HTTPStatus.SERVICE_UNAVAILABLE:
        diagnostic = Diagnostic(
            "service_unavailable", f"{name} is temporarily unavailable.", retry_at
        )
    else:
        diagnostic = Diagnostic("http_error", f"{name} usage request failed.")
    raise KeyHttpError(diagnostic)
