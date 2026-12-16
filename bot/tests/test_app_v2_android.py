"""Protocol v2's Android releases (2.9, one per app 2.30): publish, serve, refuse what is not newer, push the phones
that update."""
from __future__ import annotations

import hashlib
import time

import pytest

from tests.fakes import V2Harness, v2_valid


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = V2Harness(tmp_path, monkeypatch)
    yield harness
    harness.close()


APK = b"PK\x03\x04" + bytes(range(256)) * 400


def publish(h: V2Harness, code: int, body: bytes = APK, name: str | None = None, app: dict | None = None, **headers):
    return h.client.put(
        "/app/v2/android/release", params={"version_code": str(code), "version_name": name or f"0.2.{code}", **(app or {})},
        content=body, headers={**h.headers, "Content-Type": "application/vnd.android.package-archive", **headers})


def device(h: V2Harness, device_id: str, token: str, capabilities: list[str]) -> None:
    body = {"kind": "fcm", "token": token, "name": device_id, "capabilities": capabilities}
    assert h.client.put(f"/app/v2/devices/{device_id}", json=body, headers=h.headers).status_code == 200


def updates(h: V2Harness) -> list[tuple[str, dict, int]]:
    return [(token, data, ttl) for token, data, ttl in h.push.sent if data["type"] == "update"]


def test_nothing_published_is_404(h) -> None:
    assert h.get("/android/release").status_code == 404
    assert h.get("/android/release").json()["error"] == "not_found"
    assert h.get("/android/release/apk").status_code == 404


def test_a_release_is_published_served_and_the_updating_phones_are_pushed(h) -> None:
    device(h, "phone", "tok-phone", ["calls", "app_update"])
    device(h, "old-phone", "tok-old", ["calls"])
    r = publish(h, 120)
    assert r.status_code == 200, r.text
    release = r.json()
    v2_valid("AndroidRelease", release)
    assert {k: release[k] for k in ("version_code", "version_name", "sha256", "size")} == {
        "version_code": 120, "version_name": "0.2.120", "sha256": hashlib.sha256(APK).hexdigest(), "size": len(APK)}
    assert release["published_by"] == "alan@web" and abs(release["published_at"] - time.time()) < 60
    assert h.get("/android/release").json() == release
    apk = h.get("/android/release/apk")
    assert apk.status_code == 200 and apk.content == APK
    assert apk.headers["content-type"] == "application/vnd.android.package-archive"
    deadline = time.time() + 5
    while not updates(h) and time.time() < deadline:
        h.get("/android/release")
    assert updates(h) == [("tok-phone", {"type": "update", "version_code": "120", "app_id": "com.asempruch.claub"}, 24 * 3600)]
    v2_valid("Push", updates(h)[0][1])


def test_only_a_newer_release_replaces_the_one_held(h) -> None:
    assert publish(h, 120).status_code == 200
    for code in (120, 119):
        r = publish(h, code, body=b"other")
        assert r.status_code == 409 and r.json()["error"] == "stale_release", r.text
    assert h.get("/android/release/apk").content == APK
    newer = b"PK newer build"
    assert publish(h, 121, body=newer).json()["sha256"] == hashlib.sha256(newer).hexdigest()
    assert h.get("/android/release/apk").content == newer
    assert [p.name for p in h.app.v2.devices.android.dir.iterdir()] == ["com.asempruch.claub"]
    assert sorted(p.name for p in (h.app.v2.devices.android.dir / "com.asempruch.claub").iterdir()) == [
        "app.apk", "release.json"]  # no leftovers


@pytest.mark.parametrize(("params", "body", "status"), [
    ({"version_code": "x", "version_name": "a"}, APK, 400),
    ({"version_code": "0", "version_name": "a"}, APK, 400),
    ({"version_code": "5", "version_name": ""}, APK, 400),
    ({"version_code": "5", "version_name": "a"}, b"", 400),
])
def test_a_bad_release_is_refused_and_nothing_is_kept(h, params, body, status) -> None:
    r = h.client.put("/app/v2/android/release", params=params, content=body, headers=h.headers)
    assert r.status_code == status, r.text
    assert h.get("/android/release").status_code == 404
    assert not h.app.v2.devices.android.dir.exists() or list(h.app.v2.devices.android.dir.iterdir()) == []


def test_releases_need_a_sign_in(h) -> None:
    assert h.client.get("/app/v2/android/release").status_code == 401
    assert h.client.get("/app/v2/android/release/apk").status_code == 401
    assert h.client.get("/app/v2/android/releases").status_code == 401
    assert h.client.put("/app/v2/android/release", params={"version_code": "5", "version_name": "a"},
                        content=APK).status_code == 401
    assert h.get("/android/release").status_code == 404


def test_each_app_keeps_its_own_release(h) -> None:
    device(h, "phone", "tok-phone", ["app_update"])
    assert h.get("/android/releases").json() == {"releases": []}
    notes = publish(h, 5, body=b"notes", name="1.5", app={"app_id": "com.example.notes", "label": "Notes"}).json()
    v2_valid("AndroidRelease", notes)
    assert (notes["app_id"], notes["label"]) == ("com.example.notes", "Notes")
    # Claub's own numbering is separate: a lower version_code than another app's is still new for Claub.
    claub = publish(h, 2).json()
    assert claub["app_id"] == "com.asempruch.claub" and "label" not in claub
    assert publish(h, 5, app={"app_id": "com.example.notes"}).status_code == 409
    listing = h.get("/android/releases").json()
    v2_valid("AndroidReleaseList", listing)
    assert listing == {"releases": [claub, notes]}
    assert h.get("/android/release", params={"app_id": "com.example.notes"}).json() == notes
    assert h.get("/android/release/apk", params={"app_id": "com.example.notes"}).content == b"notes"
    assert h.get("/android/release/apk").content == APK
    assert h.get("/android/release", params={"app_id": "com.example.gone"}).status_code == 404
    for bad in ("notes", "com..x", "com.example/../x", "1com.x"):
        assert h.get("/android/release", params={"app_id": bad}).status_code == 400, bad
    assert publish(h, 9, app={"app_id": "../etc"}).status_code == 400
    deadline = time.time() + 5
    while len(updates(h)) < 2 and time.time() < deadline:
        h.get("/android/releases")
    assert sorted(d["app_id"] for _, d, _ in updates(h)) == ["com.asempruch.claub", "com.example.notes"]
