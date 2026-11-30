"""값 수정 · 확정 · 수정 이력 (REQ-B1-06, 02-API명세.md §2.3 PATCH /photos/{id}/values).

- 값을 바꾸면 reason 필수 (없으면 400). 바꾼 값마다 이력(이전 값 · 새 값 · 사유 · 수정자 · 시각)을 남긴다.
- confirm: true면 보낸 값 전부 confirmed (바뀐 값은 edited). needs_check 값을 보내지 않고 확정하면 400.
- 이미 확정된 값을 다시 확정하거나 고치면 409 ALREADY_CONFIRMED. 완료된 건의 사진은 409 CASE_COMPLETED.
- 단, 관리 화면(`allow_reedit`)은 열린 건(다시 연 건 포함)의 확정 값을 사유와 함께 고칠 수 있다 (#39):
  고친 값은 `edited`로 다시 확정, 이력 + 감사 로그 `value.reedit`(이전 값 · 새 값 · 사유 · 이전 상태 · 이전 확정자).
- 칸별 형식 · 범위 규칙(app/rules.py) 밖 값은 사유 없이 확정 못 한다 → 400 OUT_OF_RULE (#42).
  사유가 있으면 확정하고 감사 로그 `value.confirm_out_of_rule`(값 · 경고 코드 · 사유).
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from sqlalchemy import exists, select, update
from sqlalchemy.orm import Session

from app.api.errors import ApiError, not_found, validation_error
from app.api.schemas import Photo, ValuesPatch
from app.models import Case as CaseRow
from app.models import local_now, to_iso
from app.models.photos import Photo as PhotoRow
from app.models.photos import ValueEdit
from app.rules import check, rules_for
from app.services import audit
from app.services.cases import PHOTO_ID_PREFIX
from app.services.events import PHOTO_VALUES, EventBroker
from app.services.photos import to_photo
from app.services.text import text_problem

CONFIRMED = frozenset({"confirmed", "edited"})
MAX_VALUES = 100  # 한 번에 보내는 값 개수 상한 (사진 1장의 칸 수보다 넉넉히)
_PHOTO_ID_RE = re.compile(rf"^{PHOTO_ID_PREFIX}([1-9]\d{{0,17}})$")


def parse_photo_id(photo_id: str) -> int:
    """`ph_301` → 301. 형식이 다르면 존재하지 않는 사진과 같게 404."""
    m = _PHOTO_ID_RE.match(photo_id)
    if m is None:
        raise not_found("사진을 찾을 수 없습니다.")
    return int(m.group(1))


def _lock_photo(db: Session, photo_pk: int) -> PhotoRow:
    """사진 행을 쓰기 잠금한 뒤 최신 상태로 읽는다.

    SQLite는 첫 쓰기에서 쓰기 잠금을 잡으므로, 읽기 전에 빈 UPDATE를 해 두면
    같은 사진의 동시 PATCH(또는 판독 결과 저장)가 읽고-고치고-쓰는 사이에 끼어들지 못한다.
    주의: 파이썬 sqlite3 기본(legacy) 트랜잭션 방식에 기댄다 — SELECT는 트랜잭션을 열지 않고 첫 UPDATE가 연다.
    엔진에서 autocommit=False나 SQLAlchemy BEGIN을 켜면 이 잠금 방식을 BEGIN IMMEDIATE로 바꿔야 한다.
    """
    locked = db.execute(update(PhotoRow).where(PhotoRow.id == photo_pk).values(id=PhotoRow.id))
    row = db.get(PhotoRow, photo_pk, populate_existing=True) if locked.rowcount == 1 else None
    if row is None or row.status == "deleted":
        # TODO(확인 필요): 다시 찍기로 지워진 사진의 값 수정 — 계약에 코드가 없어 없는 사진과 같게 404
        raise not_found("사진을 찾을 수 없습니다.")
    return row


def _was_edited(db: Session, photo_pk: int, key: str) -> bool:
    return bool(
        db.scalar(select(exists().where(ValueEdit.photo_id == photo_pk, ValueEdit.value_key == key)))
    )


def patch_values(
    db: Session,
    photo_id: str,
    body: ValuesPatch,
    *,
    actor: str,
    events: EventBroker | None = None,
    allow_reedit: bool = False,
    category_lookup: Callable[[str], Mapping[str, Any] | None] | None = None,
) -> Photo:
    photo_pk = parse_photo_id(photo_id)
    if len(body.values) > MAX_VALUES:
        raise validation_error({"values": f"한 번에 {MAX_VALUES}개까지 보낼 수 있습니다."})
    try:
        photo = _lock_photo(db, photo_pk)
        case = db.get(CaseRow, photo.case_id, populate_existing=True)
        if case is None or case.status != "open":
            raise ApiError(409, "CASE_COMPLETED", "완료된 건입니다. 건을 다시 열면 고칠 수 있어요.")
        if photo.status != "done":
            # TODO(확인 필요): 판독 실패(failed) 사진에 값을 손으로 넣는 흐름 — 계약에 없어 지금은 판독이 끝난 사진만
            raise validation_error({"photo": "판독이 끝난 사진만 값을 수정·확정할 수 있습니다."})

        # 판독 결과 순서 그대로 두고, 고칠 값만 위치(index)로 찾는다
        rules = rules_for(category_lookup(case.category) if category_lookup else None, photo.item_key, case.options or {})
        stored: list[dict[str, Any]] = [dict(v) for v in photo.values or []]
        positions: dict[str, list[int]] = {}
        for pos, v in enumerate(stored):
            positions.setdefault(str(v.get("key")), []).append(pos)

        fields: dict[str, str] = {}
        already: list[str] = []
        out_of_rule: dict[str, str] = {}
        flagged: dict[str, list[str]] = {}  # 칸 key → 사유와 함께 확정하는 규칙 밖 경고 코드
        seen: set[str] = set()
        targets: list[tuple[int, Any]] = []  # (stored 위치, 요청 값)
        for i, change in enumerate(body.values):
            where = f"values.{i}"
            if change.key in seen:
                fields[f"{where}.key"] = "같은 값을 두 번 보냈습니다."
                continue
            seen.add(change.key)
            found = positions.get(change.key, [])
            if not found:
                fields[f"{where}.key"] = "이 사진에 없는 값입니다."
                continue
            if len(found) > 1:
                # TODO(확인 필요): 값 key가 사진 안에서 유일한지 (모듈 계약에 명시 없음) — 어느 값인지 몰라 거부
                fields[f"{where}.key"] = "같은 이름의 값이 여러 개라 고칠 수 없습니다."
                continue
            old = stored[found[0]]
            changed = change.value != old.get("value")
            if problem := text_problem(change.value):
                fields[f"{where}.value"] = problem
            elif body.confirm and not change.value.strip():
                # TODO(확인 필요): 빈 값을 확정해도 되는지 (해당 없음 칸 등) — 지금은 거부
                fields[f"{where}.value"] = "빈 값은 확정할 수 없습니다."
            if changed and not (change.reason or "").strip():
                fields[f"{where}.reason"] = "값을 바꾸면 사유를 적어야 합니다."
            elif change.reason is not None and (problem := text_problem(change.reason)):
                fields[f"{where}.reason"] = problem
            reedit = allow_reedit and changed  # 값을 안 바꾼 재확정은 두 번 누름이라 그대로 409
            problems = check(change.value, rules[change.key]) if change.key in rules else []
            confirming = reedit or (body.confirm and old.get("status") not in CONFIRMED)  # 이미 확정된 값은 아래 409
            if problems and confirming:
                if (change.reason or "").strip():
                    flagged[change.key] = [code for code, _ in problems]
                else:
                    out_of_rule[f"{where}.reason"] = " ".join(why for _, why in problems) + " 확정하려면 사유를 적어 주세요."
            if old.get("status") in CONFIRMED and (changed or body.confirm) and not reedit:
                already.append(change.key)
            targets.append((found[0], change))
        if body.confirm:
            for key in dict.fromkeys(str(v.get("key")) for v in stored if v.get("status") == "needs_check"):
                if key not in seen:
                    fields[f"values[{key}]"] = "확인 필요 값을 확인하지 않고 확정할 수 없습니다."
        if fields:
            raise validation_error(fields)
        if out_of_rule:
            raise ApiError(400, "OUT_OF_RULE", "형식 · 범위 밖 값은 사유를 적어야 확정할 수 있습니다.", {"fields": out_of_rule})
        if already:
            hint = "고치려면 새 값과 사유를 적어 주세요." if allow_reedit else "사무실 화면에서 사유를 적어 고칠 수 있어요."
            raise ApiError(409, "ALREADY_CONFIRMED", f"이미 확정된 값입니다. {hint}", {"keys": already})

        now = local_now()
        dirty = False
        for pos, change in targets:
            value = stored[pos]
            changed = change.value != value.get("value")
            was_confirmed = value.get("status") in CONFIRMED
            if changed:
                db.add(
                    ValueEdit(
                        photo_id=photo.id,
                        case_id=photo.case_id,
                        value_key=change.key,
                        old_value=str(value.get("value") or ""),
                        new_value=change.value,
                        reason=(change.reason or "").strip(),
                        edited_by=actor,
                        edited_at=now,
                    )
                )
                detail = {"key": change.key, "old": str(value.get("value") or ""), "new": change.value,
                          "reason": (change.reason or "").strip()}
                if was_confirmed:
                    detail |= {"prev_status": value.get("status"), "prev_confirmed_by": value.get("confirmed_by")}
                audit.record(
                    db, "value.reedit" if was_confirmed else "value.edit", photo_id, actor=actor,
                    case_pk=photo.case_id, detail=detail,
                )
                value["value"] = change.value
                dirty = True
            if body.confirm or (changed and was_confirmed):  # 확정 값을 고치면 바로 다시 확정
                edited = changed or _was_edited(db, photo.id, change.key)
                value["status"] = "edited" if edited else "confirmed"
                value["confirmed_by"] = actor
                value["confirmed_at"] = to_iso(now)
                dirty = True
        if not dirty:  # 바뀐 것이 없으면 쓰지 않는다 (건 갱신 시각 · 알림이 헛돌지 않게)
            db.rollback()
            return to_photo(photo)
        for key, codes in flagged.items():
            change = next(c for _, c in targets if c.key == key)
            audit.record(
                db, "value.confirm_out_of_rule", photo_id, actor=actor, case_pk=photo.case_id,
                detail={"key": key, "value": change.value, "codes": codes, "reason": (change.reason or "").strip()},
            )
        if body.confirm:
            keys = [change.key for _, change in targets]
            audit.record(db, "value.confirm", photo_id, actor=actor, case_pk=photo.case_id, detail={"keys": keys})
        photo.values = stored  # JSON 칸은 새 목록을 넣어야 바뀐 것으로 저장된다
        case.updated_at = now
        db.commit()
    except BaseException:
        db.rollback()
        raise
    result = to_photo(photo)
    if events is not None:
        events.publish(PHOTO_VALUES, {"photo_id": result.id, "case_id": result.case_id})
    return result
