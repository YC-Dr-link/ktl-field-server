"""칸별 형식 · 범위 규칙 (#42, ktl-hub#22 C5) — 판독 저장 · 확정 · 화면(`GET /categories`)이 같은 표를 쓴다.

규칙 한 칸:
- `{type: number, min, max, decimals, suspect: [[lo, hi], …]}` — 숫자 칸. decimals = 화면 소수 자릿수(정확히)
- `{type: text, pattern}` — 문자 칸 (정규식 전체 일치)
- `{by_option: {bam1020: {…}, mezus610: {…}}}` — 측정기 옵션별 (접수 건 options 값으로 고름, 모르면 규칙 없음)
categories.yaml 항목에 `rules: {칸 key: 규칙}`이 있으면 아래 기본 표보다 앞선다.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from decimal import Decimal
import re
from typing import Any

OUT_OF_RANGE = "OUT_OF_RANGE"
LOOKS_LIKE_DATE = "LOOKS_LIKE_DATE"
LOOKS_LIKE_RECEIPT = "LOOKS_LIKE_RECEIPT"
PRE_MEASURE_SCREEN = "PRE_MEASURE_SCREEN"
BAD_FORMAT = "BAD_FORMAT"
SUSPECT_VALUE = "SUSPECT_VALUE"

_DATE = re.compile(r"(19|20)\d{2}(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])")
_RECEIPT = re.compile(r"\d{2}-\d{6}-\d{2}(-\d{1,2})?")
_NUMBER = re.compile(r"-?\d+(\.\d+)?")
_ZERO_SCREEN = re.compile(r"0\.0+")  # 측정 전 화면 0.000

_FLOW = {"type": "number", "min": 0.1, "max": 30}  # TODO(확인 필요): 유량계(defender · alicat)별 상한
_FILM = {"type": "number", "min": 0.1, "max": 2, "decimals": 3, "suspect": [[0.99, 1.02]]}  # 1.0 근처 = Cv 줄 오독
_CERT = {
    "cert": {
        "prev_receipt": {"type": "text", "pattern": r"제?\s*\d{2}-\d{6}-\d{2}(-\d{1,2})?\s*호?"},
        "approval_no": {"type": "text", "pattern": r"제?[A-Z]+-\d{4}-\d+호?"},
        # TODO(확인 필요): 제조사 · 제조번호 형식 — 문서에 없어 검사 안 함
    }
}
# shortcut: categories.yaml(ktl-field-modules)에 rules가 들어오기 전 임시 표 — 들어오면 이 표를 지운다 (ktl-hub#22 C5)
DEFAULT_RULES: dict[str, dict[str, dict[str, Any]]] = {
    "sampling": {
        **_CERT,
        **{item: {"flow": _FLOW} for item in ("prec_1", "prec_2", "prec_3", "flow_1", "flow_2", "flow_3")},
    },
    "dust": {
        **_CERT,
        **{item: {"value": _FILM} for item in ("span_film", "span_1", "span_2", "mid_film")},
        # TODO(확인 필요): 반복성 단위 · 범위 — 스팬처럼 mg/cm²로 가정
        **{f"rep_{n}": {"value": {k: v for k, v in _FILM.items() if k != "suspect"}} for n in (1, 2, 3)},
        **{f"blank_{n}": {"value": {"by_option": {
            "bam1020": {"type": "number", "min": -0.1, "max": 0.1},  # mg/m³
            # TODO(확인 필요): MEZUS 공시험(μg/m³ 정수) 범위
            "mezus610": {"type": "number", "min": -100, "max": 100, "decimals": 0},
        }}} for n in (1, 2, 3)},
        "meas_flow": {"value": {"type": "number", "min": 1, "max": 30}},
    },
}


def item_rules(category: Mapping[str, Any], item_key: str) -> dict[str, Any]:
    """촬영 항목의 칸별 규칙 (기본 표 + categories.yaml `rules`). 측정기 옵션은 아직 고르지 않은 모양."""
    rules = dict(DEFAULT_RULES.get(str(category.get("category")), {}).get(item_key, {}))
    for item in category.get("items") or []:
        if item.get("key") == item_key:
            rules |= item.get("rules") or {}
    return rules


def rules_for(category: Mapping[str, Any] | None, item_key: str, options: Mapping[str, str]) -> dict[str, dict]:
    """칸 key → 이 접수 건(측정기 옵션)에 맞는 규칙. 옵션을 몰라 못 고르는 칸은 뺀다."""
    out: dict[str, dict] = {}
    for key, rule in item_rules(category or {}, item_key).items():
        by_option = rule.get("by_option")
        if by_option is not None:
            rule = next((by_option[v] for v in options.values() if v in by_option), None)
        if rule:
            out[key] = rule
    return out


def check(value: str, rule: Mapping[str, Any]) -> list[tuple[str, str]]:
    """규칙 밖이면 [(경고 코드, 이유)] — 가장 앞선 이유 하나. 빈 값은 검사하지 않는다 (빈 값 확정은 따로 막는다)."""
    v = value.strip()
    if not v:
        return []
    if rule.get("type") == "text":
        ok = re.fullmatch(str(rule.get("pattern", ".*")), v)
        return [] if ok else [(BAD_FORMAT, "형식이 맞지 않습니다.")]
    if rule.get("type") != "number":
        return []
    if _DATE.fullmatch(v):
        return [(LOOKS_LIKE_DATE, "날짜(워터마크)처럼 보입니다.")]
    if _RECEIPT.fullmatch(v):
        return [(LOOKS_LIKE_RECEIPT, "접수번호처럼 보입니다.")]
    if v.endswith(".") or _ZERO_SCREEN.fullmatch(v):
        return [(PRE_MEASURE_SCREEN, "측정 전 · 메뉴 화면 값일 수 있습니다.")]
    if not _NUMBER.fullmatch(v):
        return [(BAD_FORMAT, "숫자만 있어야 합니다 (부호 +, 단위 · 글자 붙음).")]
    n, decimals = Decimal(v), rule.get("decimals")
    lo, hi = rule.get("min"), rule.get("max")
    if (lo is not None and n < Decimal(str(lo))) or (hi is not None and n > Decimal(str(hi))):
        return [(OUT_OF_RANGE, f"범위({lo}~{hi}) 밖입니다.")]
    if decimals is not None and len(v.partition(".")[2]) != decimals:
        return [(BAD_FORMAT, f"소수 {decimals}자리여야 합니다.")]
    if any(Decimal(str(a)) <= n <= Decimal(str(b)) for a, b in rule.get("suspect") or []):
        return [(SUSPECT_VALUE, "다른 줄을 읽은 값일 수 있습니다.")]
    return []


def apply(values: Iterable[dict[str, Any]], rules: Mapping[str, Mapping[str, Any]]) -> list[dict[str, str]]:
    """판독 값 중 규칙 밖인 것을 신뢰도와 관계없이 needs_check로 바꾸고 경고 목록을 돌려준다."""
    warnings: list[dict[str, str]] = []
    for value in values:
        rule = rules.get(str(value.get("key")))
        for code, why in check(str(value.get("value") or ""), rule) if rule else []:
            value["status"] = "needs_check"
            warnings.append({"code": code, "message": f"{value.get('label') or value.get('key')}: {why}"})
    return warnings
