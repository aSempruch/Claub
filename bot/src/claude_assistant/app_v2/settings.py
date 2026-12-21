"""Protocol v2's instance-level routes: settings, pins, server status and selectable models."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from claude_assistant.app_v2.request import Refusal, read_body, want
from claude_assistant.embedded_mcp import status_response

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2

log = logging.getLogger(__name__)


class SettingsRoutes:
    """``/settings``, ``/pins/*``, ``/status`` and ``/models`` handlers."""

    def __init__(self, v2: AppV2) -> None:
        self.v2 = v2
        self.core = v2.core
        self.store = v2.store
        self.wire = v2.wire

    async def pins(self, request: Request) -> Response:
        return JSONResponse(self.wire.pins_json())

    def _pins_change(self, flipped: list[dict]) -> JSONResponse:
        """The pins and every topic and conversation whose ``pinned`` the change flipped, as they are now."""
        tree = self.wire.tree()
        topics = [self.wire.topic_json(tree.topics[p["id"]], tree) for p in flipped
                  if p["kind"] == "topic" and p["id"] in tree.topics]
        shown = self.wire.conversations_by_id([p["id"] for p in flipped if p["kind"] == "conversation"], tree)
        return JSONResponse({"pins": self.wire.pins_json(), "topics": topics, "conversations": list(shown.values())})

    def _pin(self, kind: Any, item_id: Any) -> dict:
        try:
            pin = self.store.pins.check(kind, item_id)
        except ValueError as exc:
            raise Refusal(400, "bad_request", str(exc)) from None
        if pin["kind"] == "conversation" and self.store.conversations.shown(pin["id"]) is None:
            raise Refusal(400, "bad_request", f"There is no conversation {pin['id']}.")
        return pin

    async def put_pins(self, request: Request) -> Response:
        """``PUT /pins``: the whole list, replaced (reorder, remove); an unknown id is 400."""
        items = want(await read_body(request), "items", list)
        pins = [self._pin(*(i.get("kind"), i.get("id")) if isinstance(i, dict) else (None, None)) for i in items]
        return self._pins_change(self.store.pins.put(pins))

    async def add_pin(self, request: Request) -> Response:
        """``POST /pins``: one more, last; pinning twice changes nothing."""
        body = await read_body(request)
        pin = self._pin(body.get("kind"), body.get("id"))
        return self._pins_change(self.store.pins.add(pin["kind"], pin["id"]))

    async def remove_pin(self, request: Request) -> Response:
        return self._pins_change(self.store.pins.remove(request.path_params["kind"], request.path_params["id"]))

    async def get(self, request: Request) -> Response:
        return JSONResponse(self.wire.settings_json())

    async def patch(self, request: Request) -> Response:
        """``PATCH /settings``: quiet hours (null turns them off) and the escalation timings (merged per key, a
        null key back to its default), ``default_ceiling``, the loudest step of a topic whose
        chain sets none (every topic's ``resolved.ceiling`` follows it), ``pinned_models`` (2.24; null
        restores the default), which ``GET /models`` lists first and marks, and ``model_efforts`` (2.27;
        merged per model id, null clears a model's default), and ``tab_order`` (2.45; Home's tabs in Alan's order,
        the whole list, the same on every client)."""
        body = await read_body(request)
        try:
            settings = await self.core.reach_engine.update_settings(
                {k: body[k] for k in ("quiet_hours", "escalation", "default_ceiling", "pinned_models", "model_efforts", "tab_order") if k in body})
        except ValueError as exc:
            raise Refusal(400, "bad_request", f"{exc}.") from None
        if self.v2.defaults["ceiling"] != settings.default_ceiling.label:
            self.v2.defaults["ceiling"] = settings.default_ceiling.label
            self.v2.stamp_defaults()
        return JSONResponse(self.wire.settings_json())

    async def status(self, request: Request) -> Response:
        return status_response(self.core.status)

    async def models(self, request: Request) -> Response:
        """``GET /models``: selectable models across Claub's configured CLI backends (protocol 2.22; ``pinned`` 2.24)."""
        from claude_assistant import model_catalog

        refresh = request.query_params.get("refresh") in ("1", "true", "yes")
        try:
            options = await model_catalog.get_models(force=refresh, providers=self.core.config.providers)
        except Exception:
            log.warning("GET /models failed", exc_info=True)
            options = []
        options = model_catalog.with_pins(
            model_catalog.with_local_models(options, self.core.config.local_models, self.core.config.providers),
            self.core.reach_engine.pinned_models())
        return JSONResponse({"models": [{"value": m.value, "label": m.label, "backend": m.backend, "pinned": m.pinned}
                                       for m in options]})
