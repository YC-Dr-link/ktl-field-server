"""사진 없는 칸에 값 넣기 (#39, 관리 API `PUT /cases/{id}/units/{n}/items/{key}/values`).

예: 먼지 BAM 세트의 중간필름 공칭값은 사진이 없고 필름 라벨 · 기록에서 옮긴다.
- 사유 필수(화면 기본 "사진 없음"), 넣는 즉시 확정, 값마다 감사 로그 `value.manual`(이전 값 · 새 값 · 사유).
- 이미 사진이 있는 칸은 사진 값을 고친다 (`PATCH /photos/{id}/values`). 직접 넣은 뒤 사진이 오면 값은 두고
  칸에 `compare_needed`만 켠다 — 그 뒤에도 이 API로 값을 고칠 수 있다.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.api.errors import ApiError, not_found, validation_error
from app.api.schemas import Case, SlotValuesPut
from app.models import Case as CaseRow
from app.models import local_now, to_iso
from app.models.photos import Photo as PhotoRow
from app.models.photos import SlotValue
from app.modules import expected_fields
from app.services import audit
from app.services.cases import CategoryLookup, get_case, parse_case_id
from app.services.events import CASE_UPDATED, EventBroker
from app.services.text import text_problem


def put_slot_values(
    db: Session,
    case_id: str,
    unit_index: int,
    item_key: str,
    body: SlotValuesPut,
    category_lookup: CategoryLookup,
    *,
    actor: str,
    events: EventBroker | None = None,
) -> Case:
    pk = parse_case_id(case_id)
    try:
        case = db.get(CaseRow, pk)
        if case is None:
            raise not_found("접수 건을 찾을 수 없습니다.")
        category = category_lookup(case.category) or {}
        if not 1 <= unit_index <= case.unit_count or not any(
            i["key"] == item_key for i in category.get("items") or []
        ):
            raise not_found("이 건에 없는 칸입니다.")
        if case.status != "open":
            raise ApiError(409, "CASE_COMPLETED", "완료된 건입니다. 건을 다시 열면 고칠 수 있어요.")

        allowed = expected_fields(category, item_key)
        reason = body.reason.strip()
        fields: dict[str, str] = {}
        if problem := ("사유를 적어야 합니다." if not reason else text_problem(reason)):
            fields["reason"] = problem
        seen: set[str] = set()
        for i, v in enumerate(body.values):
            if v.key in seen:
                fields[f"values.{i}.key"] = "같은 값을 두 번 보냈습니다."
            elif v.key not in allowed:
                fields[f"values.{i}.key"] = "이 칸에 없는 값입니다."
            elif problem := ("빈 값은 넣을 수 없습니다." if not v.value.strip() else text_problem(v.value)):
                fields[f"values.{i}.value"] = problem
            seen.add(v.key)
        if fields:
            raise validation_error(fields)

        row = db.scalar(
            select(SlotValue).where(
                SlotValue.case_id == pk, SlotValue.unit_index == unit_index, SlotValue.item_key == item_key
            )
        )
        has_photo = db.scalar(
            select(
                exists().where(
                    PhotoRow.case_id == pk,
                    PhotoRow.unit_index == unit_index,
                    PhotoRow.item_key == item_key,
                    PhotoRow.status != "deleted",
                )
            )
        )
        if row is None and has_photo:
            raise validation_error({"item_key": "사진이 있는 칸입니다. 사진 값을 고쳐 주세요."})

        now = local_now()
        stored: dict[str, dict[str, Any]] = {str(v["key"]): dict(v) for v in (row.values if row else [])}
        changed = False
        for v in body.values:
            old = stored.get(v.key, {}).get("value")
            if old == v.value:
                continue
            # TODO(확인 필요): 값 표시 이름 — categories.yaml에 칸(value) 이름이 없어 key를 그대로 씀
            stored[v.key] = {
                "key": v.key, "label": v.key, "value": v.value, "unit": None, "confidence": 1.0, "bbox": None,
                "status": "confirmed", "confirmed_by": actor, "confirmed_at": to_iso(now),
            }
            audit.record(
                db, "value.manual", f"{case_id}/{unit_index}/{item_key}", actor=actor, case_pk=pk,
                detail={"key": v.key, "old": old, "new": v.value, "reason": reason, "source": "직접 입력(사진 없음)"},
            )
            changed = True
        if changed:
            values = [stored[k] for k in allowed if k in stored]  # categories.yaml export 순서로
            if row is None:
                db.add(SlotValue(case_id=pk, unit_index=unit_index, item_key=item_key, values=values,
                                 updated_by=actor, updated_at=now))
            else:
                row.values, row.updated_by, row.updated_at = values, actor, now
            case.updated_at = now
            db.commit()
        else:
            db.rollback()
    except BaseException:
        db.rollback()
        raise
    if changed and events is not None:
        events.publish(CASE_UPDATED, {"case_id": case_id})
    return get_case(db, case_id, category_lookup)
