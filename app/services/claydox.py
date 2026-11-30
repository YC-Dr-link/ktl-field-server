"""Claydox 입력값 — 내보내기 칼럼마다 머리글 이름 · 단위 · 환산 규칙 (#41, ktl-hub#22 C4).

규칙 한 칸 = `{label, unit, convert}`. `convert`는 문자열 하나 또는 측정기 옵션별 사전
(`{bam1020: x1000, mezus610: number}` — 접수 건 options 값으로 고른다).
- `number`  : 숫자 칸. 앞의 `+`만 뗀다 (화면 자릿수 · 끝 0 그대로)
- `x1000`   : ×1000 정수 (mg/cm² → μg/cm², mg/m³ → μg/m³)
- `receipt` : 직전접수번호에서 `제` · `호` · 공백을 뗀다
categories.yaml export 칸이 사전(`{key, label, unit, convert}`)이면 그 값이 아래 기본 규칙보다 앞선다.
단위 글자는 cp949로 쓸 수 있는 그리스 문자 μ(U+03BC)를 쓴다 (마이크로 기호 µ U+00B5는 cp949에 없음).
"""
from __future__ import annotations

from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

PHOTO_FIRST = "photo_first"

_CERT = {
    "cert.prev_receipt": {"label": "직전접수번호", "convert": "receipt"},
    "cert.approval_no": {"label": "형식승인번호"},
    "cert.maker": {"label": "제조사"},
    "cert.serial": {"label": "제조번호"},
}
_FLOW = {"unit": "L/min", "convert": "number"}
_FILM = {"unit": "μg/cm²", "convert": "x1000"}
# 먼지 BAM 공시험은 mg/m³로 보여 ×1000, MEZUS는 표보기가 이미 μg/m³라 그대로
_BLANK = {"unit": "μg/m³", "convert": {"bam1020": "x1000", "mezus610": "number"}}

# shortcut: categories.yaml(ktl-field-modules)에 unit · convert가 들어오기 전 임시 표 — 들어오면 이 표를 지운다 (ktl-hub#22 C4)
DEFAULT_RULES: dict[str, dict[str, dict[str, Any]]] = {
    "sampling": {
        **_CERT,
        **{f"{item}.flow": _FLOW for item in ("prec_1", "prec_2", "prec_3", "flow_1", "flow_2", "flow_3")},
    },
    "dust": {
        **_CERT,
        **{f"{item}.value": _FILM for item in ("span_film", "span_1", "span_2", "mid_film")},
        **{f"blank_{n}.value": _BLANK for n in (1, 2, 3)},
        "meas_flow.value": {"unit": "LPM", "convert": "number"},
        # TODO(확인 필요): 직선성 · 반복성의 단위 · 환산, 온도 · 압력 · 습도 단위(압력 mmHg → hPa 환산 여부) — 지금은 판독 값 그대로
        "env.temp": {"label": "온도"},
        "env.pressure": {"label": "압력"},
        "env.humidity": {"label": "습도"},
    },
}


def column_rules(category: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """export 칸마다 (칼럼 key, 규칙). 규칙의 label이 없으면 촬영 항목 이름, 그것도 없으면 key."""
    defaults = DEFAULT_RULES.get(str(category.get("category")), {})
    item_labels = {str(i.get("key")): str(i.get("label")) for i in category.get("items") or []}
    out: list[tuple[str, dict[str, Any]]] = []
    for entry in category.get("export") or []:
        # TODO(확인 필요): categories.yaml 사전 칸의 이름(key · unit · convert)은 ktl-hub#22 C4 확정 전 제안
        key = str(entry.get("key")) if isinstance(entry, Mapping) else str(entry)
        rule = {**defaults.get(key, {}), **(entry if isinstance(entry, Mapping) else {})}
        if key == PHOTO_FIRST:
            rule.setdefault("label", "사진파일명(첫번째)")
        rule.setdefault("label", item_labels.get(key.partition(".")[0], key))
        out.append((key, rule))
    return out


def header(rule: Mapping[str, Any]) -> str:
    return f"{rule['label']}({rule['unit']})" if rule.get("unit") else str(rule["label"])


def to_claydox(value: str, rule: Mapping[str, Any], options: Mapping[str, str]) -> str:
    """저장된 확정값 → Claydox에 넣을 값. 측정기 옵션을 몰라 규칙을 못 고르거나 숫자가 아니면 값 그대로."""
    convert = rule.get("convert")
    if isinstance(convert, Mapping):
        convert = next((convert[v] for v in options.values() if v in convert), None)
    text = value.strip()
    if convert == "receipt":
        return "".join(text.replace("제", "").replace("호", "").split())
    if convert not in ("number", "x1000"):
        return value
    number = text[1:] if text.startswith("+") else text
    if convert == "number":
        return number
    try:
        # TODO(확인 필요): ×1000 뒤 소수가 남을 때 반올림(지금 사사오입) vs 버림
        return str(int((Decimal(number) * 1000).quantize(Decimal(1), rounding=ROUND_HALF_UP)))
    except (InvalidOperation, ValueError, OverflowError):  # 숫자 아님 · NaN · 무한대
        return value
