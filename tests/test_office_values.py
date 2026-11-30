"""#39 사무실에서 값 넣기 — 다시 연 건의 확정 값 고치기 · 사진 없는 칸 값 넣기 · 건 완료 조건.

가짜 판독 값은 DB로 직접 넣는다 (tests/test_exports.py와 같은 방식). 값은 모두 가짜.
"""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from tests.test_exports import ADMIN, CERT_VALUES, _download, _export, _photo, _set_read
from tests.test_photos import _new_case, _upload, env  # noqa: F401  (env는 fixture)

FLOW_DONE = [{"key": "flow", "label": "유량", "value": "1.002", "confidence": 0.93, "status": "auto"}]


def _patch(client: TestClient, photo_id: str, values: list[dict], prefix: str = "/api/v1", confirm: bool = True):
    return client.patch(f"{prefix}/photos/{photo_id}/values", json={"values": values, "confirm": confirm})


def _csv_row(admin: TestClient, case_id: str) -> list[str]:
    res = _export(admin, case_id, encoding="utf-8")
    assert res.status_code == 202, res.text
    return _download(admin, res.json()["id"]).decode("utf-8").splitlines()[1].split(",")


def _audit(admin: TestClient, case_id: str, action: str) -> list[dict]:
    log = admin.get(f"{ADMIN}/audit", params={"case_id": case_id}).json()
    assert log["chain_ok"] is True
    return [e for e in log["items"] if e["action"] == action]


def test_reopened_case_confirmed_value_reedit_flows_to_csv(env, tmp_path: Path) -> None:
    mobile, admin, _ = env
    case_id = mobile.post(
        "/api/v1/cases", json={"receipt_no": "26-000123-01", "category": "sampling", "unit_count": 1, "options": {}}
    ).json()["id"]
    cert = _photo(mobile, tmp_path, case_id, 1, "cert", CERT_VALUES)
    wrong = [{"key": "approval_no", "value": "Avg:1234", "reason": "가짜 오입력"}]
    assert _patch(mobile, cert["id"], wrong).status_code == 200
    flow = _photo(mobile, tmp_path, case_id, 1, "prec_1", FLOW_DONE)
    assert _patch(mobile, flow["id"], [{"key": "flow", "value": "1.002"}]).status_code == 200
    _photo(mobile, tmp_path, case_id, 1, "plate", [])  # 판독 없는 필수 칸 — 사진만 있으면 통과
    assert mobile.post(f"/api/v1/cases/{case_id}/complete").json()["status"] == "completed"

    fix = [{"key": "approval_no", "value": "1234", "reason": "접두어가 같이 들어감"}]
    done = _patch(admin, cert["id"], fix, prefix=ADMIN)
    assert done.status_code == 409
    assert done.json()["error"]["code"] == "CASE_COMPLETED"
    assert "다시 열면" in done.json()["error"]["message"]

    assert admin.post(f"{ADMIN}/cases/{case_id}/reopen", json={"reason": "제조번호 정정"}).status_code == 200
    phone = _patch(mobile, cert["id"], fix)  # 휴대폰은 여전히 409, 다음 행동 안내
    assert phone.status_code == 409
    assert phone.json()["error"]["code"] == "ALREADY_CONFIRMED"
    assert "관리자" not in phone.json()["error"]["message"]
    again = _patch(admin, cert["id"], [{"key": "approval_no", "value": "Avg:1234"}], prefix=ADMIN)
    assert again.status_code == 409  # 값을 안 바꾼 재확정은 두 번 누름
    no_reason = _patch(admin, cert["id"], [{"key": "approval_no", "value": "1234"}], prefix=ADMIN)
    assert no_reason.status_code == 400

    res = _patch(admin, cert["id"], fix, prefix=ADMIN, confirm=False)
    assert res.status_code == 200, res.text
    value = res.json()["values"][0]
    assert (value["value"], value["status"], value["confirmed_by"]) == ("1234", "edited", "admin")
    [entry] = _audit(admin, case_id, "value.reedit")
    assert entry["detail"] == {
        "key": "approval_no", "old": "Avg:1234", "new": "1234", "reason": "접두어가 같이 들어감",
        "prev_status": "edited", "prev_confirmed_by": "ts_1",
    }

    assert admin.post(f"{ADMIN}/cases/{case_id}/complete").status_code == 200
    assert _csv_row(admin, case_id)[1:] == ["1234", "1.002"]


def test_photoless_slot_value_completes_case_and_csv(env, tmp_path: Path) -> None:
    _, admin, _ = env
    case_id = admin.post(
        f"{ADMIN}/cases", json={"receipt_no": "26-000123-01", "category": "dust", "unit_count": 1}
    ).json()["id"]
    cert = _upload(admin, case_id, item_key="cert", prefix=ADMIN).json()
    _set_read(tmp_path, cert["id"], CERT_VALUES)
    assert _patch(admin, cert["id"], [{"key": "approval_no", "value": "FAKE-0001-1"}], prefix=ADMIN).status_code == 200

    blocked = admin.post(f"{ADMIN}/cases/{case_id}/complete")
    assert blocked.status_code == 409
    assert blocked.json()["error"]["detail"]["unconfirmed"] == [
        {"unit_index": 1, "item_key": "film_mid", "status": "empty"}
    ]

    url = f"{ADMIN}/cases/{case_id}/units/1/items/film_mid/values"
    assert admin.put(url, json={"values": [{"key": "nominal", "value": "1.0"}], "reason": " "}).status_code == 400
    assert admin.put(url, json={"values": [{"key": "other", "value": "1.0"}]}).status_code == 400
    assert admin.put(
        f"{ADMIN}/cases/{case_id}/units/2/items/film_mid/values", json={"values": [{"key": "nominal", "value": "1.0"}]}
    ).status_code == 404
    photo_slot = admin.put(
        f"{ADMIN}/cases/{case_id}/units/1/items/cert/values", json={"values": [{"key": "approval_no", "value": "x"}]}
    )
    assert photo_slot.status_code == 400  # 사진이 있는 칸은 사진 값을 고친다

    res = admin.put(url, json={"values": [{"key": "nominal", "value": "1.234"}]})  # 사유 기본 "사진 없음"
    assert res.status_code == 200, res.text
    item = res.json()["units"][0]["items"][1]
    assert (item["status"], item["photo_id"], item["compare_needed"]) == ("confirmed", None, False)
    assert (item["manual_values"][0]["value"], item["manual_values"][0]["status"]) == ("1.234", "confirmed")
    [entry] = _audit(admin, case_id, "value.manual")
    assert entry["detail"] == {
        "key": "nominal", "old": None, "new": "1.234", "reason": "사진 없음", "source": "직접 입력(사진 없음)"
    }

    # 나중에 사진이 오면 값은 두고 대조 필요만 표시
    late = _upload(admin, case_id, item_key="film_mid", prefix=ADMIN).json()
    _set_read(tmp_path, late["id"], [{"key": "nominal", "value": "9.999", "confidence": 0.9, "status": "auto"}])
    item = admin.get(f"{ADMIN}/cases/{case_id}").json()["units"][0]["items"][1]
    assert (item["status"], item["photo_id"], item["compare_needed"]) == ("confirmed", late["id"], True)

    done = admin.post(f"{ADMIN}/cases/{case_id}/complete")
    assert done.status_code == 200, done.text
    assert _csv_row(admin, case_id)[1:] == ["FAKE-0001-1", "1.234"]
    again = admin.put(url, json={"values": [{"key": "nominal", "value": "2.0"}]})
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "CASE_COMPLETED"


def test_complete_blocks_unconfirmed_and_pending(env, tmp_path: Path) -> None:
    mobile, _, _ = env
    case_id = _new_case(mobile)  # 기기 2대
    _photo(mobile, tmp_path, case_id, 1, "prec_1", FLOW_DONE)  # 자동 판독만 (미확정)
    res = mobile.post(f"/api/v1/cases/{case_id}/complete")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "UNCONFIRMED_VALUES"
    slots = {(s["unit_index"], s["item_key"]): s["status"] for s in res.json()["error"]["detail"]["unconfirmed"]}
    assert slots[(1, "prec_1")] == "done"
    assert slots[(2, "cert")] == "empty"
    assert mobile.get(f"/api/v1/cases/{case_id}").json()["status"] == "open"


def test_admin_actor_header_only_for_active_tester(env, tmp_path: Path) -> None:
    mobile, admin, _ = env  # env가 만든 시험자 ts_1 (활성)
    case_id = _new_case(mobile)
    cert = _photo(mobile, tmp_path, case_id, 1, "cert", CERT_VALUES)
    fix = [{"key": "approval_no", "value": "가짜-0002", "reason": "가짜 정정"}]
    res = admin.patch(f"{ADMIN}/photos/{cert['id']}/values", json={"values": fix, "confirm": True},
                      headers={"X-KTL-Actor": "ts_1"})
    assert res.json()["values"][0]["confirmed_by"] == "ts_1"
    for header in ("ts_99", "admin", "ts_1; drop"):  # 없는 시험자 · 형식 틀림 → admin
        new_case = admin.post(f"{ADMIN}/cases", json={"receipt_no": "26-000123-01", "category": "sampling",
                                                      "unit_count": 1}, headers={"X-KTL-Actor": header})
        assert new_case.json()["created_by"] == "admin"
    admin.patch(f"{ADMIN}/testers/ts_1", json={"active": False})
    off = admin.post(f"{ADMIN}/cases", json={"receipt_no": "26-000123-01", "category": "sampling", "unit_count": 1},
                     headers={"X-KTL-Actor": "ts_1"})
    assert off.json()["created_by"] == "admin"  # 비활성 시험자
