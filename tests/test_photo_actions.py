"""#37 변경 API — DELETE /photos/{id} · POST /photos/{id}/retry · POST /cases/{id}/complete."""
from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from tests.test_photos import _new_case, _upload, env  # noqa: F401  (env는 fixture)
from tests.test_reading import _db_path, _wait_photo, live  # noqa: F401  (live는 fixture)

ADMIN = "/api/admin/v1"
CONFIRMED = [{"key": "flow", "label": "유량", "value": "1.002", "unit": None, "confidence": 0.95, "bbox": None,
              "status": "confirmed"}]


def _set(client, photo_id: str, status: str, values=None) -> None:
    with sqlite3.connect(_db_path(client)) as con:
        con.execute(
            "UPDATE photos SET status = ?, \"values\" = ? WHERE id = ?",
            (status, json.dumps(values or []), int(photo_id.removeprefix("ph_"))),
        )


def _events(client, monkeypatch) -> list:
    sent: list = []
    monkeypatch.setattr(client.app.state.event_broker, "publish", lambda name, data: sent.append((name, data)))
    return sent


def _audit_actions(client) -> list[str]:
    with sqlite3.connect(_db_path(client)) as con:
        return [r[0] for r in con.execute("SELECT action FROM audit_log ORDER BY seq")]


def _original_sha(storage_dir, photo: dict) -> str:
    return hashlib.sha256(next((storage_dir / "originals").rglob(photo["stored_name"])).read_bytes()).hexdigest()


# ── DELETE /photos/{id} ──────────────────────────────────────────────

@pytest.mark.parametrize("prefix", ["/api/v1", ADMIN])
def test_delete_is_soft_and_keeps_original(env, monkeypatch, prefix: str) -> None:
    mobile, admin, storage_dir = env
    client = mobile if prefix == "/api/v1" else admin
    sent = _events(client, monkeypatch)
    photo = _upload(mobile, _new_case(mobile)).json()

    res = client.request("DELETE", f"{prefix}/photos/{photo['id']}", json={"reason": "흐림"})
    assert res.status_code == 204 and res.content == b""
    assert client.get(f"{prefix}/photos/{photo['id']}").json()["status"] == "deleted"
    assert _original_sha(storage_dir, photo) == photo["sha256"]
    assert sent[-1] == ("photo.status", {"photo_id": photo["id"], "case_id": photo["case_id"], "unit_index": 1,
                                         "item_key": "prec_1", "status": "deleted"})
    assert _audit_actions(client)[-1] == "photo.delete"
    assert client.request("DELETE", f"{prefix}/photos/{photo['id']}", json={"reason": "흐림"}).status_code == 404


@pytest.mark.parametrize("body", [{}, {"reason": "  "}, {"reason": "a\x00b"}])
def test_delete_needs_reason(env, body) -> None:
    mobile, _, _ = env
    photo = _upload(mobile, _new_case(mobile)).json()
    res = mobile.request("DELETE", f"/api/v1/photos/{photo['id']}", json=body)
    assert res.status_code == 400 and res.json()["error"]["code"] == "VALIDATION"


def test_delete_and_retry_on_completed_case_409(env) -> None:
    mobile, admin, _ = env
    case_id = _new_case(mobile)
    photo = _upload(mobile, case_id).json()
    _set(mobile, photo["id"], "failed")
    with sqlite3.connect(_db_path(mobile)) as con:
        con.execute("UPDATE cases SET status = 'completed'")
    res = mobile.request("DELETE", f"/api/v1/photos/{photo['id']}", json={"reason": "흐림"})
    assert res.status_code == 409 and res.json()["error"]["code"] == "CASE_COMPLETED"
    res = admin.post(f"{ADMIN}/photos/{photo['id']}/retry")
    assert res.status_code == 409 and res.json()["error"]["code"] == "CASE_COMPLETED"


# ── POST /photos/{id}/retry ──────────────────────────────────────────

def test_retry_failed_photo_requeues(env, monkeypatch) -> None:
    mobile, _, storage_dir = env
    sent = _events(mobile, monkeypatch)
    photo = _upload(mobile, _new_case(mobile)).json()
    _set(mobile, photo["id"], "failed")
    jobs = mobile.app.state.read_queue.jobs

    res = mobile.post(f"/api/v1/photos/{photo['id']}/retry")
    assert res.status_code == 202 and res.json()["status"] == "queued" and res.json()["error"] is None
    assert [j.photo_id for j in jobs] == [photo["id"], photo["id"]]  # 업로드 · 다시 판독
    assert sent[-1][0] == "photo.status" and sent[-1][1]["status"] == "queued"
    assert _audit_actions(mobile)[-1] == "photo.retry"
    assert _original_sha(storage_dir, photo) == photo["sha256"]


@pytest.mark.parametrize("status", ["queued", "reading", "done"])
def test_retry_only_failed_400(env, status: str) -> None:
    mobile, _, _ = env
    photo = _upload(mobile, _new_case(mobile)).json()
    _set(mobile, photo["id"], status)
    res = mobile.post(f"/api/v1/photos/{photo['id']}/retry")
    assert res.status_code == 400 and res.json()["error"]["code"] == "VALIDATION"


def test_retry_reads_again_with_fake_module(live) -> None:
    """완료 기준: 실패한 사진에 retry → 실제 판독 큐가 다시 읽어 값이 채워진다."""
    _, admin, _ = live
    case_id = admin.post(f"{ADMIN}/cases", json={"receipt_no": "26-000123-01", "category": "sampling", "unit_count": 1}).json()["id"]
    photo_id = _upload(admin, case_id, item_key="prec_1", prefix=ADMIN).json()["id"]
    _wait_photo(admin, photo_id)
    _set(admin, photo_id, "failed")
    assert admin.post(f"{ADMIN}/photos/{photo_id}/retry").status_code == 202
    photo = _wait_photo(admin, photo_id)
    assert photo["status"] == "done" and any(v["key"] == "flow" for v in photo["values"])


# ── POST /cases/{id}/complete ────────────────────────────────────────

def test_complete_lists_unconfirmed_then_completes(env, monkeypatch) -> None:
    mobile, admin, storage_dir = env
    sent = _events(mobile, monkeypatch)
    case_id = _new_case(mobile)  # 기기 2대 × (cert · plate · prec_1), 모두 필수
    prec = _upload(mobile, case_id, item_key="prec_1").json()
    plate = _upload(mobile, case_id, item_key="plate").json()
    _set(mobile, plate["id"], "done")  # 판독 없는 사진

    res = mobile.post(f"/api/v1/cases/{case_id}/complete")
    assert res.status_code == 409
    unconfirmed = res.json()["error"]["detail"]["unconfirmed"]
    reasons = {(u["unit_index"], u["item_key"]): u["reason"] for u in unconfirmed}
    assert reasons == {(1, "cert"): "no_photo", (1, "prec_1"): "not_read", (2, "cert"): "no_photo",
                       (2, "plate"): "no_photo", (2, "prec_1"): "no_photo"}

    _set(mobile, prec["id"], "done", [{**CONFIRMED[0], "status": "auto"}])
    res = mobile.post(f"/api/v1/cases/{case_id}/complete")
    entry = next(u for u in res.json()["error"]["detail"]["unconfirmed"] if u["item_key"] == "prec_1")
    assert entry == {"unit_index": 1, "item_key": "prec_1", "photo_id": prec["id"], "reason": "unconfirmed_values",
                     "keys": ["flow"]}
    assert mobile.get(f"/api/v1/cases/{case_id}").json()["status"] == "open"  # 409면 그대로

    _set(mobile, prec["id"], "done", CONFIRMED)
    for unit, key in ((1, "cert"), (2, "cert"), (2, "plate"), (2, "prec_1")):
        pid = _upload(mobile, case_id, unit_index=unit, item_key=key).json()["id"]
        _set(mobile, pid, "done", CONFIRMED if key != "plate" else [])
    res = mobile.post(f"/api/v1/cases/{case_id}/complete")
    assert res.status_code == 200 and res.json()["status"] == "completed"
    assert sent[-1] == ("case.updated", {"case_id": case_id})
    assert _audit_actions(mobile)[-1] == "case.complete"
    assert _original_sha(storage_dir, prec) == prec["sha256"]

    again = admin.post(f"{ADMIN}/cases/{case_id}/complete")
    assert again.status_code == 409 and again.json()["error"]["code"] == "CASE_COMPLETED"
    assert _upload(mobile, case_id).status_code == 409  # 완료 후 사진 추가 불가


def test_complete_unknown_case_404(env) -> None:
    mobile, _, _ = env
    assert mobile.post("/api/v1/cases/case_999/complete").status_code == 404


def test_openapi_documents_change_routes(env) -> None:
    mobile, admin, _ = env
    for client, prefix in ((mobile, "/api/v1"), (admin, ADMIN)):
        paths = client.get("/openapi.json").json()["paths"]
        delete = paths[f"{prefix}/photos/{{photo_id}}"]["delete"]
        assert "204" in delete["responses"] and "requestBody" in delete
        assert "202" in paths[f"{prefix}/photos/{{photo_id}}/retry"]["post"]["responses"]
        assert "409" in paths[f"{prefix}/cases/{{case_id}}/complete"]["post"]["responses"]
