"""#42 칸별 형식 · 범위 검사 — 틀린 판독값이 '자동'으로 들어오거나 사유 없이 확정되지 않게.

값은 전부 합성 값 (실제 데이터 아님). 분류 이름 · 칸 key는 ktl-field-modules categories.yaml과 같은 모양.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import rules
from app.worker import ReadJob
from app.worker.queue import ReadQueue
from app.worker.values import to_api_values
from tests.test_values import _db, _patch, _read_photo
from tests.test_photos import env  # noqa: F401  (env는 fixture)
from tests.test_worker import make_photo, recorder, stub_readers  # noqa: F401  (fixture)

SAMPLING = {"category": "sampling", "items": []}
DUST = {"category": "dust", "items": []}
BAM, MEZUS = {"dust_model": "bam1020"}, {"dust_model": "mezus610"}


def _read(category: dict, options: dict, item: str, key: str, value: str, confidence: float) -> tuple[str, list[str]]:
    """판독 저장과 같은 순서(신뢰도 판정 → 규칙)로 상태 · 경고 코드를 낸다."""
    values = to_api_values([{"key": key, "label": key, "value": value, "confidence": confidence}])
    warnings = rules.apply(values, rules.rules_for(category, item, options))
    return values[0]["status"], [w["code"] for w in warnings]


@pytest.mark.parametrize(
    ("category", "options", "item", "key", "value", "confidence", "code"),
    [
        (SAMPLING, {"flowmeter_type": "defender"}, "flow_3", "flow", "20261029", 0.80, rules.LOOKS_LIKE_DATE),
        (SAMPLING, {"flowmeter_type": "alicat"}, "prec_2", "flow", "+5.013", 0.96, rules.BAD_FORMAT),
        (DUST, BAM, "span_film", "value", "1.004", 0.999, rules.SUSPECT_VALUE),
        (DUST, BAM, "span_1", "value", "648185", 0.99, rules.OUT_OF_RANGE),
        (DUST, BAM, "rep_1", "value", "486132", 0.99, rules.OUT_OF_RANGE),
        (DUST, BAM, "blank_1", "value", "24.6", 0.87, rules.OUT_OF_RANGE),
        (DUST, MEZUS, "blank_2", "value", "246", 1.0, rules.OUT_OF_RANGE),
        (DUST, BAM, "meas_flow", "value", "2.", 0.95, rules.PRE_MEASURE_SCREEN),
        (DUST, BAM, "span_2", "value", "0.000", 0.95, rules.PRE_MEASURE_SCREEN),
        (SAMPLING, {}, "prec_1", "flow", "26-000123-01", 0.95, rules.LOOKS_LIKE_RECEIPT),
        (SAMPLING, {}, "cert", "approval_no", "Avg:1234", 0.95, rules.BAD_FORMAT),
    ],
)
def test_wrong_reads_are_never_auto(category, options, item, key, value, confidence, code) -> None:
    assert _read(category, options, item, key, value, confidence) == ("needs_check", [code])


@pytest.mark.parametrize(
    ("category", "options", "item", "key", "value"),
    [
        (SAMPLING, {"flowmeter_type": "defender"}, "flow_3", "flow", "1.0306"),
        (DUST, BAM, "span_1", "value", "0.883"),
        (DUST, BAM, "blank_1", "value", "-0.004"),
        (DUST, MEZUS, "blank_1", "value", "-4"),  # MEZUS 공시험은 μg/m³ 정수
        (SAMPLING, {}, "cert", "prev_receipt", "제 26-000100-01 호"),
        (SAMPLING, {}, "cert", "approval_no", "FAKE-0001-1"),
    ],
)
def test_normal_values_stay_auto(category, options, item, key, value) -> None:
    assert _read(category, options, item, key, value, 0.95) == ("auto", [])


def test_unknown_instrument_skips_option_rule_and_yaml_rules_win() -> None:
    assert "value" not in rules.rules_for(DUST, "blank_1", {})  # 측정기를 몰라 공시험 범위를 고르지 않는다
    category = {"category": "dust", "items": [{"key": "span_1", "rules": {"value": {"type": "number", "max": 1000}}}]}
    assert rules.rules_for(category, "span_1", BAM) == {"value": {"type": "number", "max": 1000}}


def test_read_queue_flags_out_of_rule_value(stub_readers: None, recorder, tmp_path: Path) -> None:  # noqa: F811
    q = ReadQueue(workers=1, timeout=5)
    q.subscribe(recorder)
    q.start()
    try:  # stub Reader는 flow = "2.000", 신뢰도 0.9를 낸다
        rule = {"flow": {"type": "number", "min": 0.1, "max": 1}}
        q.submit(ReadJob("ph_ok", make_photo(tmp_path / "img", "ph.jpg"), "ok", "stub", rules=rule))
        outcome = recorder.wait("ph_ok")
    finally:
        q.stop()
    assert outcome.values[0]["status"] == "needs_check"
    assert [w["code"] for w in outcome.warnings] == [rules.OUT_OF_RANGE]


def test_confirm_out_of_rule_needs_reason(env, tmp_path: Path) -> None:  # noqa: F811
    mobile, admin, _ = env
    bad = [{"key": "flow", "label": "유량", "value": "+5.013", "confidence": 0.96, "status": "auto"}]
    _, photo_id = _read_photo(mobile, tmp_path, bad)

    res = _patch(mobile, photo_id, [{"key": "flow", "value": "+5.013"}], confirm=True)
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "OUT_OF_RULE" and "values.0.reason" in error["detail"]["fields"]
    # 범위 밖으로 고쳐도 마찬가지 — 고칠 때 쓴 사유가 곧 범위 밖 확정 사유
    assert _patch(mobile, photo_id, [{"key": "flow", "value": "99"}], confirm=True).status_code == 400

    reason = "SLPM 줄이 맞음을 사진으로 확인"
    res = _patch(mobile, photo_id, [{"key": "flow", "value": "+5.013", "reason": reason}], confirm=True)
    assert res.status_code == 200 and res.json()["values"][0]["status"] == "confirmed"
    with _db(tmp_path) as conn:
        detail = conn.execute("SELECT detail FROM audit_log WHERE action = 'value.confirm_out_of_rule'").fetchone()
    assert json.loads(detail[0]) == {"key": "flow", "value": "+5.013", "codes": ["BAD_FORMAT"], "reason": reason}


def test_normal_value_confirms_without_reason(env, tmp_path: Path) -> None:  # noqa: F811
    mobile, _, _ = env
    ok = [{"key": "flow", "label": "유량", "value": "1.0306", "confidence": 0.95, "status": "auto"}]
    _, photo_id = _read_photo(mobile, tmp_path, ok)
    assert _patch(mobile, photo_id, [{"key": "flow", "value": "1.0306"}], confirm=True).status_code == 200
