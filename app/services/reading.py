"""판독 연결 (#36): 사진 → 판독 작업, 판독 결과 → DB 저장 → SSE, 재시작 때 남은 사진 다시 넣기.

판독 큐(app/worker/queue.py)는 DB를 모른다. 여기서 큐 알림을 받아 DB에 쓰고, 쓴 뒤에만 SSE를 보낸다
(화면은 `photo.values`를 받자마자 `GET /photos/{id}`로 다시 받으므로 그때 DB에 값이 있어야 한다).
"""
from __future__ import annotations

from collections.abc import Callable
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.models import Case as CaseRow
from app.models import local_now
from app.models.photos import Photo as PhotoRow
from app.modules import NO_READER, expected_fields
from app.rules import rules_for
from app.services import audit
from app.services.cases import CategoryLookup, format_case_id, format_photo_id
from app.services.settings import read_settings
from app.services.values import parse_photo_id

if TYPE_CHECKING:
    from app.worker import ReadJob, ReadOutcome, ReadQueue

logger = logging.getLogger(__name__)

PENDING = ("queued", "reading")
Listener = Callable[["ReadJob", "ReadOutcome"], None]


def photo_job(db: Session, row: PhotoRow, storage_dir: Path, category_lookup: CategoryLookup) -> ReadJob:
    """사진 행 → 판독 작업. 신뢰도 기준 · 제한 시간은 지금 관리 설정에서 읽는다 (재시작 없이 반영)."""
    from app.worker import ReadJob  # 판독 큐 → 이 모듈 순환 import를 피한다

    case = db.get(CaseRow, row.case_id)
    category = category_lookup(case.category) if case is not None else None
    cfg = read_settings(db)
    return ReadJob(
        photo_id=format_photo_id(row.id),
        image_path=str(storage_dir / row.original_path),
        item_key=row.item_key,
        reader=None if row.reader == NO_READER else row.reader,
        expected_keys=tuple(expected_fields(category or {}, row.item_key)),
        case_id=format_case_id(row.case_id),
        unit_index=row.unit_index,
        timeout=float(cfg.read_timeout_s),
        confidence_threshold=cfg.confidence_threshold,
        rules=rules_for(category, row.item_key, case.options or {} if case is not None else {}),
    )


def save_outcome(db: Session, photo_pk: int, outcome: ReadOutcome) -> bool:
    """판독 상태 · 결과를 저장한다. 사진이 아직 판독 대기 · 중일 때만 (다시 찍기로 지운 사진을 되살리지 않게).

    상태 조건을 건 UPDATE 한 번이 곧 잠금이다 (`values._lock_photo`처럼 첫 쓰기가 쓰기 잠금을 잡는다).
    저장했으면 True.
    """
    if outcome.status == "reading":
        changed = db.execute(
            update(PhotoRow).where(PhotoRow.id == photo_pk, PhotoRow.status == "queued").values(status="reading")
        )
        db.commit()
        return changed.rowcount == 1
    try:
        changed = db.execute(
            update(PhotoRow)
            .where(PhotoRow.id == photo_pk, PhotoRow.status.in_(PENDING))
            .values(
                status=outcome.status,
                values=outcome.values,
                warnings=outcome.warnings,
                error=outcome.error,
                read_ms=outcome.read_ms,
            )
        )
        if changed.rowcount != 1:
            db.rollback()
            return False
        case_pk = db.scalar(select(PhotoRow.case_id).where(PhotoRow.id == photo_pk))
        db.execute(update(CaseRow).where(CaseRow.id == case_pk).values(updated_at=local_now()))
        audit.record(
            db, f"photo.read_{outcome.status}", format_photo_id(photo_pk), actor=audit.SYSTEM_ACTOR, case_pk=case_pk,
            detail={"values": len(outcome.values), "error": outcome.error, "read_ms": outcome.read_ms},
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return True


def saving_listener(session_factory: sessionmaker[Session], then: Listener) -> Listener:
    """판독 큐 알림 → DB 저장, 저장된 것만 `then`(SSE)으로 넘긴다. 저장 실패는 큐가 로그로 남긴다
    (사진은 queued · reading에 남아 다음 시작 때 다시 판독된다)."""

    def listener(job: ReadJob, outcome: ReadOutcome) -> None:
        photo_pk = parse_photo_id(job.photo_id)
        with session_factory() as db:
            saved = save_outcome(db, photo_pk, outcome)
        if saved:
            then(job, outcome)

    return listener


def resubmit_pending(
    session_factory: sessionmaker[Session], storage_dir: Path, category_lookup: CategoryLookup, queue: ReadQueue
) -> int:
    """서버 시작 시: 이전 실행에서 판독을 끝내지 못한 사진(queued · reading)을 다시 큐에 넣는다."""
    with session_factory() as db:
        rows = db.scalars(select(PhotoRow).where(PhotoRow.status.in_(PENDING)).order_by(PhotoRow.id)).all()
        jobs = [photo_job(db, row, storage_dir, category_lookup) for row in rows]
    for job in jobs:
        queue.submit(job)
    return len(jobs)
