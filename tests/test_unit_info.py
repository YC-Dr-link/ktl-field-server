"""#44 기기마다 세부 접수번호 · 설치장소 → 개별접수번호(접수번호-세부)가 내보내기 첫 칼럼.

장소 이름 · 번호는 모두 가짜 값.
"""
from __future__ import annotations

from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient

from tests.test_exports import CERT_VALUES, _confirm, _download, _export, _photo
from tests.test_photos import NEW_CASE, env  # noqa: F401  (env는 fixture)

ADMIN = "/api/admin/v1"


def _create(client: TestClient, **body) -> dict:
    res = client.post("/api/v1/cases", json={**NEW_CASE, **body})
    assert res.status_code == 201, res.text
    return res.json()


def _units(case: dict) -> list[tuple[str | None, str | None]]:
    return [(u["sub_no"], u["place"]) for u in case["units"]]


def test_two_units_with_sub_numbers_export_full_receipt_rows(env, tmp_path: Path) -> None:
    """완료 기준: 기기 2대에 세부 · 장소를 넣으면 CSV 2행 첫 칼럼이 접수번호-세부."""
    mobile, admin, _ = env
    case = _create(mobile, unit_count=2, units=[{"sub_no": "1", "place": "가짜장소A"}, {"sub_no": "2", "place": "가짜장소B"}])
    assert _units(case) == [("1", "가짜장소A"), ("2", "가짜장소B")]
    cert = _photo(mobile, tmp_path, case["id"], 1, "cert", CERT_VALUES)
    _confirm(mobile, cert["id"], [{"key": "approval_no", "value": "가짜-0001"}])

    body = _export(admin, case["id"], encoding="utf-8").json()
    lines = _download(admin, body["id"]).decode("utf-8-sig").split("\r\n")
    assert lines[0].split(",")[0] == "개별접수번호"
    assert [line.split(",")[0] for line in lines[1:3]] == ["26-000123-01-1", "26-000123-01-2"]
    assert body["file_name"].startswith("26-000123-01_")  # 여러 대면 파일 이름은 접수번호만


def test_without_sub_numbers_case_works_as_before(env) -> None:
    """완료 기준: 세부 없이도 건을 만들고, 개별접수번호 칸은 접수번호 그대로."""
    mobile, admin, _ = env
    case = _create(mobile)
    assert _units(case) == [(None, None), (None, None)]
    assert [r[0] for r in _export(admin, case["id"]).json()["preview"]["rows"]] == ["26-000123-01"] * 2


def test_pasted_full_receipt_is_split(env) -> None:
    mobile, admin, _ = env
    case = _create(mobile, receipt_no="26-000123-01-12", unit_count=1)
    assert case["receipt_no"] == "26-000123-01" and _units(case) == [("12", None)]
    body = _export(admin, case["id"]).json()
    assert body["file_name"].startswith("26-000123-01-12_")  # 1대 건은 파일 이름에 세부
    assert body["preview"]["rows"][0][0] == "26-000123-01-12"

    explicit = _create(mobile, receipt_no="26-000123-01-3", units=[{"sub_no": "5"}])
    assert _units(explicit)[0] == ("5", None)  # 1번 기기에 따로 준 세부가 먼저


def test_create_validation(env) -> None:
    mobile, _, _ = env
    for body in (
        {"receipt_no": "26-000123-01-123"},
        {"receipt_no": "26-000123-01-"},
        {"units": [{"sub_no": "1"}] * 3},  # 기기 2대보다 많음
        {"units": [{"sub_no": "a"}]},
        {"units": [{"place": "x" * 51}]},
    ):
        res = mobile.post("/api/v1/cases", json={**NEW_CASE, **body})
        assert res.status_code == 400, body


def test_update_unit_needs_reason_to_change_and_keeps_history(env) -> None:
    mobile, admin, _ = env
    case_id = _create(mobile)["id"]
    url = f"/api/v1/cases/{case_id}/units/2"

    res = mobile.patch(url, json={"sub_no": "2", "place": "가짜장소B"})  # 처음 넣기는 사유 없이
    assert res.status_code == 200, res.text
    assert _units(res.json()) == [(None, None), ("2", "가짜장소B")]

    res = mobile.patch(url, json={"place": "가짜장소C"})  # 있던 값을 바꾸면 사유 필수
    assert res.status_code == 400 and "reason" in res.json()["error"]["detail"]["fields"]
    res = admin.patch(f"{ADMIN}/cases/{case_id}/units/2", json={"place": "가짜장소C", "reason": "장소 잘못 적음"})
    assert res.status_code == 200 and _units(res.json())[1] == ("2", "가짜장소C")  # 보낸 칸만 바뀜
    res = admin.patch(f"{ADMIN}/cases/{case_id}/units/2", json={"sub_no": None, "reason": "세부 없음"})
    assert _units(res.json())[1] == (None, "가짜장소C")

    log = admin.get(f"{ADMIN}/audit", params={"case_id": case_id}).json()["items"]
    edits = [e["detail"] for e in log if e["action"] == "case.unit_info"]
    assert [e["reason"] for e in edits] == [None, "장소 잘못 적음", "세부 없음"]
    assert edits[1]["from"] == {"sub_no": "2", "place": "가짜장소B"} and edits[1]["to"]["place"] == "가짜장소C"


def test_update_unit_errors(env, tmp_path: Path) -> None:
    mobile, _, _ = env
    case_id = _create(mobile)["id"]
    assert mobile.patch(f"/api/v1/cases/{case_id}/units/3", json={"sub_no": "3"}).status_code == 404  # 2대뿐
    assert mobile.patch(f"/api/v1/cases/{case_id}/units/1", json={}).status_code == 400
    assert mobile.patch(f"/api/v1/cases/{case_id}/units/1", json={"sub_no": "123"}).status_code == 400
    assert mobile.patch("/api/v1/cases/case_999/units/1", json={"sub_no": "1"}).status_code == 404

    with sqlite3.connect(tmp_path / "test.db") as conn:  # 완료된 건
        conn.execute("UPDATE cases SET status = 'completed' WHERE id = ?", (int(case_id.removeprefix("case_")),))
    res = mobile.patch(f"/api/v1/cases/{case_id}/units/1", json={"sub_no": "1"})
    assert res.status_code == 409 and res.json()["error"]["code"] == "CASE_COMPLETED"
