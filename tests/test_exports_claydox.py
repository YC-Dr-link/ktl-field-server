"""#41 내보내기 1행 = Claydox 한 화면 — 환산 · 한국어 머리글 · 측정기별 단위 · BOM · header/values 옵션.

값은 전부 합성 값 (실제 데이터 아님). 분류 칸 구성은 ktl-field-modules categories.yaml의 sampling · dust export와 같은 모양.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import claydox
from app.services.exports import build_photo_table, encode
from tests.test_exports import ADMIN, CERT_VALUES, _confirm, _download, _export, _photo
from tests.test_photos import _new_case, env  # noqa: F401  (env는 fixture)

CERT = ["cert.prev_receipt", "cert.approval_no", "cert.maker", "cert.serial"]
SAMPLING = {
    "category": "sampling",
    "items": [{"key": "prec_1", "label": "정밀오차 1"}, {"key": "prec_2", "label": "정밀오차 2"}],
    "export": ["photo_first", *CERT, "prec_1.flow", "prec_2.flow"],
}
DUST = {
    "category": "dust",
    "items": [{"key": "span_1", "label": "스팬 1"}, {"key": "blank_1", "label": "공시험 1"},
              {"key": "meas_flow", "label": "측정유량"}],
    "export": ["photo_first", *CERT, "span_1.value", "blank_1.value", "meas_flow.value"],
}
CERT_READ = {"prev_receipt": "제 26-000100-01 호", "approval_no": "가짜-0001", "maker": "가짜제조", "serial": "SN-0001"}


def _photo_row(pk: int, item: str, values: dict[str, str]) -> SimpleNamespace:
    vals = [{"key": k, "value": v, "status": "confirmed"} for k, v in values.items()]
    return SimpleNamespace(id=pk, unit_index=1, item_key=item, stored_name=f"p{pk}.jpg", status="done", values=vals)


def _table(category: dict, options: dict, reads: dict[str, dict[str, str]], values: str = "claydox"):
    rules = claydox.column_rules(category)
    photos = [_photo_row(i, item, v) for i, (item, v) in enumerate({"cert": CERT_READ, **reads}.items(), start=1)]
    return build_photo_table([k for k, _ in rules], 1, photos, [r for _, r in rules], options, values)


@pytest.mark.parametrize(
    ("category", "options", "reads", "expected"),
    [
        # 먼지 BAM: 스팬 mg/cm² 0.883 → 883, 공시험 mg/m³ -0.004 → -4, 유량은 자릿수 그대로
        (DUST, {"dust_model": "bam1020"}, {"span_1": {"value": "0.883"}, "blank_1": {"value": "-0.004"},
                                            "meas_flow": {"value": "16.70"}}, ["883", "-4", "16.70"]),
        # 먼지 MEZUS: 공시험은 표보기가 이미 μg/m³ → ×1000 하지 않는다
        (DUST, {"dust_model": "mezus610"}, {"span_1": {"value": "0.883"}, "blank_1": {"value": "-4"},
                                             "meas_flow": {"value": "16.70"}}, ["883", "-4", "16.70"]),
        # 시료채취 Defender · Alicat: 화면 자릿수 그대로(끝 0 유지), + 떼기
        (SAMPLING, {"flowmeter_type": "defender"}, {"prec_1": {"flow": "1.020"}, "prec_2": {"flow": "4.990"}},
         ["1.020", "4.990"]),
        (SAMPLING, {"flowmeter_type": "alicat"}, {"prec_1": {"flow": "+1.000"}, "prec_2": {"flow": "+5.013"}},
         ["1.000", "5.013"]),
    ],
)
def test_four_sets_match_transcription_screen(category, options, reads, expected) -> None:
    row = _table(category, options, reads).rows[0]
    assert row[:5] == ["p1.jpg", "26-000100-01", "가짜-0001", "가짜제조", "SN-0001"]  # 제 · 호 뗌
    assert row[5:] == expected


def test_korean_header_with_units_is_cp949_safe() -> None:
    table = _table(DUST, {"dust_model": "bam1020"}, {})
    assert table.labels == ["사진파일명(첫번째)", "직전접수번호", "형식승인번호", "제조사", "제조번호",
                            "스팬 1(μg/cm²)", "공시험 1(μg/m³)", "측정유량(LPM)"]
    assert encode(table, "csv", "cp949", "ko").decode("cp949").startswith("사진파일명(첫번째),직전접수번호,")


def test_unknown_instrument_keeps_stored_value() -> None:
    # 측정기 옵션이 없으면 공시험 환산을 고를 수 없다 → 추측하지 않고 저장값 그대로
    assert _table(DUST, {}, {"blank_1": {"value": "-0.004"}}).rows[0][6] == "-0.004"


@pytest.mark.parametrize(("raw", "out"), [("0.8834", "883"), ("0.8835", "884"), ("-0.0004", "0"), ("abc", "abc")])
def test_x1000_rounding_and_non_numbers(raw: str, out: str) -> None:
    assert claydox.to_claydox(raw, {"convert": "x1000"}, {}) == out


def test_raw_and_both_modes() -> None:
    reads = {"span_1": {"value": "0.883"}}
    assert _table(DUST, {"dust_model": "bam1020"}, reads, "raw").rows[0][5] == "0.883"
    both = _table(DUST, {"dust_model": "bam1020"}, reads, "both")
    assert both.rows[0][5] == "883" and both.labels[8] == "직전접수번호(원래값)"
    assert both.columns[-3:] == ["span_1.value:raw", "blank_1.value:raw", "meas_flow.value:raw"]
    assert both.rows[0][-3] == "0.883" and len(both.rows[0]) == len(both.labels) == 8 + 7  # photo_first는 한 벌만


def test_yaml_export_entry_overrides_default_rule() -> None:
    category = {**DUST, "export": [{"key": "span_1.value", "label": "스팬", "unit": "mg/cm²", "convert": "number"}]}
    table = _table(category, {"dust_model": "bam1020"}, {"span_1": {"value": "+0.883"}})
    assert (table.columns, table.labels, table.rows[0]) == (["span_1.value"], ["스팬(mg/cm²)"], ["0.883"])


def test_api_header_options_bom_and_file_name(env, tmp_path: Path) -> None:
    mobile, admin, _ = env
    case_id = _new_case(mobile)
    cert = _photo(mobile, tmp_path, case_id, 1, "cert", CERT_VALUES)
    _confirm(mobile, cert["id"], [{"key": "approval_no", "value": "가짜-0001"}])

    body = _export(admin, case_id, encoding="utf-8").json()
    assert body["file_name"] == "26-000123-01_시료채취.csv"
    raw = _download(admin, body["id"])
    assert raw[:3] == b"\xef\xbb\xbf"  # Excel이 한글을 바로 읽게
    assert raw.decode("utf-8-sig").startswith("개별접수번호,사진파일명(첫번째),형식승인번호,정밀오차 1(L/min)\r\n")
    assert _export(admin, case_id).json()["file_name"] == "26-000123-01_시료채취_2.csv"  # 덮어쓰지 않음

    none = _export(admin, case_id, header="none").json()
    assert _download(admin, none["id"]).decode("cp949").split("\r\n")[0] == f"26-000123-01,{cert['stored_name']},가짜-0001,"
    keys = _export(admin, case_id, header="keys", values="both").json()
    assert keys["preview"]["columns"] == ["receipt_no_full", "photo_first", "cert.approval_no", "prec_1.flow",
                                          "cert.approval_no:raw", "prec_1.flow:raw"]
    res = admin.post(f"{ADMIN}/cases/{case_id}/exports", json={"kind": "photo_values", "format": "csv", "values": "x"})
    assert res.status_code == 400
