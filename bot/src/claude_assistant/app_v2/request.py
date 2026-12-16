"""Shared HTTP request parsing and error refusals for protocol v2 routes."""
from __future__ import annotations

import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from claude_assistant.app_wire import error

log = logging.getLogger(__name__)


class Refusal(Exception):
    """An error answer (spec section 13): status, code, a sentence for a person, details."""

    def __init__(self, status: int, code: str, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details

    def response(self) -> JSONResponse:
        response = error(self.status, self.code, self.message, self.details)
        if self.status == 503 and self.details and "retry_after_s" in self.details:
            response.headers["Retry-After"] = str(self.details["retry_after_s"])
        return response


def refuse_foreign_origin(headers: Any, own: str | None) -> None:
    """``Refusal`` 403 ``forbidden_origin`` for a request whose ``Origin`` is not *own* (``app.url``), ``null``
    included, whoever signed it: a hosted page (an opaque origin) or another site cannot act as the user even
    if a CSP mistake let it reach the API. A request without ``Origin`` (Android, same-origin GETs) passes."""
    origin = headers.get("origin")
    if origin is not None and origin != own:
        log.info("Request refused: Origin %r is not this instance's", origin[:200])
        raise Refusal(403, "forbidden_origin", "Requests from other sites are refused.")


def flag(request: Request, name: str) -> bool:
    return request.query_params.get(name, "").lower() in ("1", "true", "yes")


def int_param(request: Request, name: str, default: int, lo: int = 0, hi: int | None = None) -> int:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise Refusal(400, "bad_request", f"{name} must be a whole number") from None
    if value < lo:
        raise Refusal(400, "bad_request", f"{name} must be at least {lo}")
    return min(value, hi) if hi is not None else value


async def read_body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise Refusal(400, "bad_request", "The body must be JSON.") from None
    if not isinstance(body, dict):
        raise Refusal(400, "bad_request", "The body must be a JSON object.")
    return body


def want(body: dict, key: str, kind: type, *, optional: bool = False, nullable: bool = False) -> Any:
    if key not in body:
        if optional:
            return None
        raise Refusal(400, "bad_request", f"{key} is required.")
    value = body[key]
    if value is None and nullable:
        return None
    if isinstance(value, bool) and kind is not bool or not isinstance(value, kind):
        raise Refusal(400, "bad_request", f"{key} has the wrong type.")
    return value


def source(request: Request) -> str:
    """Where a user message was written, from the client's name (the fake's rule)."""
    name = request.headers.get("x-claub-client", "").split("/", 1)[0].strip()
    return "web" if name == "web" else "app"
