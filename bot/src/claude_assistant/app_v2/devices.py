"""Protocol v2's device, push-registration, presence last-seen and Android-release routes."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

from claude_assistant.app_android import APK_MIME, AndroidReleases, ReleaseError
from claude_assistant.app_events import MAX_DEVICE_ID
from claude_assistant.app_v2.request import Refusal, read_body, want
from claude_assistant.store import Device
from claude_assistant.webpush import checked_subscription

if TYPE_CHECKING:
    from claude_assistant.app_v2 import AppV2

log = logging.getLogger(__name__)


class DeviceRoutes:
    """``/devices/*``, ``/push/webpush-key``, device last-seen tracking and ``/android/release*``."""

    def __init__(self, v2: AppV2) -> None:
        self.v2 = v2
        self.connector = v2.connector
        self.store = v2.store
        # The Android app's release (2.9), beside the app's files in data/.
        self.android = AndroidReleases(v2.connector.files.dir.parent / "android")
        # When each device's last_seen_at was last written.
        self._seen: dict[str, float] = {}

    # --- Devices and push registration (spec section 11) ---

    def _device_json(self, device: Device) -> dict:
        return {"id": device.device_id, "kind": device.kind, "name": device.name, "client": device.client,
                "capabilities": list(device.capabilities), "actor": device.actor,
                "last_seen_at": device.last_seen_at, "push": self.connector.notifications.device_health(device)}

    async def list(self, request: Request) -> Response:
        """``GET /devices``: every registered device."""
        return JSONResponse({"devices": [self._device_json(d) for d in self.store.devices.all()]})

    async def put(self, request: Request) -> Response:
        """``PUT /devices/{id}``: register this client for pushes, or replace what it registered before."""
        device_id = request.path_params["id"]
        body = await read_body(request)
        kind = want(body, "kind", str)
        name = want(body, "name", str)
        capabilities = [c for c in want(body, "capabilities", list) if isinstance(c, str) and len(c) <= 64]
        if len(device_id) > MAX_DEVICE_ID or len(name) > 200 or len(capabilities) > 32:
            raise Refusal(400, "bad_request", "The device id, name or capabilities are too long.")
        if kind == "fcm":
            target = want(body, "token", str).strip()
            if not target or len(target) > 4096:
                raise Refusal(400, "bad_request", "token must be the device's FCM token.")
        elif kind == "webpush":
            if self.connector.webpush is None:
                raise Refusal(503, "unavailable", "This server has no Web Push.")
            try:
                target = checked_subscription(body.get("subscription"), self._origin(request))
            except ValueError as exc:
                raise Refusal(400, "bad_request", f"{exc}.") from None
        else:
            raise Refusal(400, "bad_request", "kind is fcm or webpush.")
        device = self.store.devices.register(
            device_id, kind=kind, target=target, name=name, capabilities=capabilities,
            client=request.headers.get("x-claub-client"), actor=request.state.actor.name)
        log.info("Device registered: %s (%s, %s) by %s", device_id, name, kind, device.actor)
        return JSONResponse(self._device_json(device))

    @staticmethod
    def _origin(request: Request) -> str:
        """The origin of the page that registers: the subject Web Push names to the browser's push service."""
        origin = request.headers.get("origin", "")
        if origin.startswith(("https://", "http://")) and len(origin) <= 300:
            return origin
        return "https://" + request.headers.get("host", "localhost")

    async def delete(self, request: Request) -> Response:
        """``DELETE /devices/{id}``: 204 whether or not it was registered."""
        self.store.devices.remove(request.path_params["id"])
        return Response(status_code=204)

    async def webpush_key(self, request: Request) -> Response:
        """``GET /push/webpush-key``: the key a browser subscribes with (the VAPID public key)."""
        if self.connector.webpush is None:
            raise Refusal(503, "unavailable", "This server has no Web Push.")
        return JSONResponse({"key": self.connector.webpush.public_key})

    # --- The Android app's release (2.9; app_android.py) ---

    def _app_id(self, request: Request) -> str:
        try:
            return self.android.app_id(request.query_params.get("app_id"))
        except ReleaseError as e:
            raise Refusal(e.status, e.code, e.message) from None

    async def android_releases(self, request: Request) -> Response:
        """``GET /android/releases`` (2.30): every app's ``AndroidRelease``."""
        return JSONResponse({"releases": self.android.all()}, headers={"Cache-Control": "no-store"})

    async def android_release(self, request: Request) -> Response:
        """``GET /android/release?app_id=``: that app's ``AndroidRelease`` (no app_id: Claub's); 404 when none was published."""
        release = self.android.current(self._app_id(request))
        if release is None:
            raise Refusal(404, "not_found", "No Android release of that app was published here.")
        return JSONResponse(release, headers={"Cache-Control": "no-store"})

    async def android_apk(self, request: Request) -> Response:
        """``GET /android/release/apk?app_id=``: the release's APK."""
        app_id = self._app_id(request)
        if self.android.current(app_id) is None:
            raise Refusal(404, "not_found", "No Android release of that app was published here.")
        return FileResponse(self.android.apk(app_id), media_type=APK_MIME, filename=f"{app_id}.apk",
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    async def publish_android_release(self, request: Request) -> Response:
        """``PUT /android/release?version_code=&version_name=&app_id=&label=``: the APK as the body, with a
        ``Content-Length``. Then every device with ``app_update`` is pushed ``UpdatePush``."""
        declared = request.headers.get("content-length", "")
        if not declared.isdigit():
            raise Refusal(411, "length_required", "A release needs a Content-Length.")
        raw_code = request.query_params.get("version_code", "")
        if not raw_code.isdigit():
            raise Refusal(400, "bad_request", "version_code must be a positive integer.")
        app_id = self._app_id(request)
        try:
            release = await self.android.publish(
                request.stream(), length=int(declared), version_code=int(raw_code),
                version_name=request.query_params.get("version_name", ""), actor=request.state.actor.name,
                app_id=app_id, label=request.query_params.get("label", ""))
        except ReleaseError as e:
            raise Refusal(e.status, e.code, e.message) from None
        log.info("Android release %s %s (%s) published by %s", app_id, release["version_code"],
                 release["version_name"], release["published_by"])
        self.connector.announce_release(app_id, release["version_code"])
        return JSONResponse(release)

    def seen(self, device_id: str, now: float) -> None:
        """A presence frame came from *device_id*: its ``last_seen_at``, written at most once a minute."""
        if now - self._seen.get(device_id, 0.0) >= 60:
            self._seen[device_id] = now
            self.store.devices.seen(device_id, now)
