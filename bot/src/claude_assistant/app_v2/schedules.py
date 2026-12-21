"""Protocol v2's schedule routes: list, pause, resume and delete."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from claude_assistant.app_v2.request import Refusal, flag
from claude_assistant.features import Schedules

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2

log = logging.getLogger(__name__)


class ScheduleRoutes:
    """``/schedules/*`` handlers."""

    def __init__(self, v2: AppV2) -> None:
        self.v2 = v2
        self.core = v2.core
        self.store = v2.store
        self.wire = v2.wire

    def _schedules_on(self) -> None:
        """``503 unavailable`` with ``schedules.enabled: false``: none fires, so none is listed or changed."""
        if self.core.feature(Schedules) is None:
            raise Refusal(503, "unavailable", "Schedules are off on this server (schedules.enabled: false).")

    async def list(self, request: Request) -> Response:
        """``GET /schedules?topic=&subtree=``: the active and paused schedules, oldest first."""
        self._schedules_on()
        topic_ids = None
        if "topic" in request.query_params:
            topic = self.v2.topic_or_404(request.query_params["topic"])
            topic_ids = self.store.topics.subtree(topic.id) if flag(request, "subtree") else [topic.id]
        schedules = self.store.schedules.list(states=("active", "paused"), topic_ids=topic_ids)
        return JSONResponse({"schedules": self.wire.schedules_json(schedules)})

    def _schedule_or_404(self, request: Request):
        self._schedules_on()
        schedule = self.store.schedules.get(request.path_params["id"])
        if schedule is None:
            raise Refusal(404, "not_found", "There is no such schedule.")
        return schedule

    def _schedule_json(self, schedule_id: str) -> JSONResponse:
        return JSONResponse(self.wire.schedules_json([self.store.schedules.get(schedule_id)])[0])

    async def pause(self, request: Request) -> Response:
        """``POST /schedules/{id}/pause``: it stops firing until resumed; one not active is left as it is."""
        schedule = self._schedule_or_404(request)
        if self.core.pause_schedule(schedule.id):
            log.info("Schedule %s paused by %s", schedule.id, request.state.actor.name)
        return self._schedule_json(schedule.id)

    async def resume(self, request: Request) -> Response:
        """``POST /schedules/{id}/resume``: a paused one runs again from its next time. While its topic is
        closed it is ``409 topic_closed``: reopening the topic resumes what closing it paused."""
        schedule = self._schedule_or_404(request)
        if schedule.state == "paused":
            topic = self.store.topics.get(schedule.topic_id)
            if topic is None or topic.state != "open":
                raise Refusal(409, "topic_closed", "This schedule's topic is closed; reopen the topic first.")
            if self.core.resume_schedule(schedule.id):
                log.info("Schedule %s resumed by %s", schedule.id, request.state.actor.name)
        return self._schedule_json(schedule.id)

    async def delete(self, request: Request) -> Response:
        """``DELETE /schedules/{id}``: 204; the feed says it is gone."""
        schedule = self._schedule_or_404(request)
        self.store.schedules.delete(schedule.id)
        log.info("Schedule %s deleted by %s", schedule.id, request.state.actor.name)
        return Response(status_code=204)
