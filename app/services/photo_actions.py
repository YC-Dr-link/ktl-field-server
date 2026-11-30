"""사진 변경 (#37, 02 §2.3): `DELETE /photos/{id}`(다시 찍기) · `POST /photos/{id}/retry`(실패한 판독 다시).

원본 파일은 어느 경우에도 건드리지 않는다. 상태는 조건부 UPDATE 한 번으로 바꿔 동시 요청이 겹쳐도 한 번만 바뀐다.
"""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.api.errors import ApiError, validation_error
from app.api.schemas import Photo
from app.models import Case as CaseRow
from app.models import local_now
from app.models.photos import Photo as PhotoRow
from app.services import audit
from app.services.cases import CategoryLookup
from app.services.events import PHOTO_STATUS, EventBroker, photo_status_data
from app.services.photos import to_photo
from app.services.reading import photo_job
from app.services.text import text_problem
from app.services.values import _lock_photo, parse_photo_id

if TYPE_CHECKING:
    from app.worker import ReadQueue


def _locked_open_photo(db: Session, photo_id: str) -> PhotoRow:
    """사진 행을 잠그고, 완료된 건이면 409. 없거나 이미 지운 사진은 404."""
    photo = _lock_photo(db, parse_photo_id(photo_id))
    case = db.get(CaseRow, photo.case_id, populate_existing=True)
    if case is None or case.status != "open":
        raise ApiError(409, "CASE_COMPLETED", "완료된 건의 사진은 바꿀 수 없습니다.")
    return photo


def _publish_status(events: EventBroker | None, photo: Photo) -> None:
    if events is not None:
        events.publish(PHOTO_STATUS, photo_status_data(photo.id, photo.case_id, photo.unit_index, photo.item_key, photo.status))


def delete_photo(db: Session, photo_id: str, reason: str, *, actor: str, events: EventBroker | None = None) -> None:
    """다시 찍기 (소프트 삭제). 사유 필수."""
    reason = reason.strip()
    if problem := ("다시 찍는 사유를 적어야 합니다." if not reason else text_problem(reason)):
        raise validation_error({"reason": problem})
    try:
        photo = _locked_open_photo(db, photo_id)
        photo.status, photo.deleted_at, photo.deleted_reason = "deleted", local_now(), reason
        audit.record(db, "photo.delete", photo_id, actor=actor, case_pk=photo.case_id, detail={"reason": reason})
        db.commit()
    except BaseException:
        db.rollback()
        raise
    _publish_status(events, to_photo(photo))


def retry_photo(
    db: Session,
    storage_dir: Path,
    photo_id: str,
    category_lookup: CategoryLookup,
    *,
    actor: str,
    read_queue: ReadQueue | None,
    events: EventBroker | None = None,
) -> Photo:
    """판독 실패(failed) 사진만 queued로 되돌려 판독 큐에 다시 넣는다.

    TODO(확인 필요): `READ_FAILED` 경고가 있는 done 사진(#43 의미 변경)도 다시 판독할지 — 계약 변경(ktl-hub#22 C1) 후.
    """
    try:
        photo = _locked_open_photo(db, photo_id)
        queued = db.execute(
            update(PhotoRow)
            .where(PhotoRow.id == photo.id, PhotoRow.status == "failed")
            .values(status="queued", values=[], warnings=[], error=None, read_ms=None)
        )
        if queued.rowcount != 1:
            # TODO(확인 필요): 실패하지 않은 사진의 retry 응답 — 계약에 없어 400 VALIDATION
            raise validation_error({"status": "판독에 실패한 사진만 다시 판독할 수 있습니다."})
        audit.record(db, "photo.retry", photo_id, actor=actor, case_pk=photo.case_id)
        db.commit()
        db.refresh(photo)
    except BaseException:
        db.rollback()
        raise
    result = to_photo(photo)
    _publish_status(events, result)
    if read_queue is not None:
        read_queue.submit(photo_job(db, photo, storage_dir, category_lookup))
    return result
