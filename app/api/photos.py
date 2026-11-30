"""사진 업로드·조회·수정 라우터 (§2.3)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_category_lookup, get_event_broker, get_settings, is_phone_app
from app.api.schemas import Photo, ValuesPatch
from app.models import ServerSettings, get_db
from app.services import photos as photo_service
from app.services import values as value_service
from app.services.cases import CategoryLookup
from app.services.events import EventBroker

router = APIRouter(tags=["photos"])


@router.post(
    "/cases/{case_id}/photos",
    response_model=Photo,
    status_code=202,
    summary="사진 업로드 → 원본 보관 후 즉시 queued. 같은 client_upload_id 재전송은 409 + 기존 사진",
)
def upload_photo(
    request: Request,
    case_id: str,
    file: UploadFile = File(description="최대 20 MB, 원본 해상도"),
    unit_index: int = Form(ge=1),
    item_key: str = Form(examples=["prec_1"]),
    client_upload_id: str = Form(json_schema_extra={"format": "uuid"}),
    original_name: str | None = Form(default=None, examples=["20260609_173001.jpg"], description="원래 파일명"),
    taken_at: str | None = Form(default=None, description="촬영 시각 ISO 8601 (taken_at_kind와 같이)"),
    taken_at_kind: str | None = Form(default=None, description="shot(앱 카메라) · file(파일 시각)"),
    db: Session = Depends(get_db),
    settings: ServerSettings = Depends(get_settings),
    lookup: CategoryLookup = Depends(get_category_lookup),
    actor: str = Depends(get_actor),
    events: EventBroker = Depends(get_event_broker),
) -> Photo:
    return photo_service.upload_photo(
        db,
        settings.storage_dir,
        case_id,
        lookup,
        unit_index=unit_index,
        item_key=item_key,
        client_upload_id=client_upload_id,
        file=file.file,
        origin=(original_name, taken_at, taken_at_kind),
        actor=actor,
        read_queue=request.app.state.read_queue,
        events=events,
    )


@router.patch(
    "/photos/{photo_id}/values",
    response_model=Photo,
    summary="값 수정·확정. 바꾼 값은 reason 필수 (관리 API는 열린 건의 확정 값도 사유와 함께 고침)",
    responses={400: {"description": "사유 없는 수정 · 확인 필요 값 미처리 확정"}, 409: {"description": "완료된 건 · 확정된 값 재확정"}},
)
def patch_photo_values(
    photo_id: str,
    body: ValuesPatch,
    db: Session = Depends(get_db),
    actor: str = Depends(get_actor),
    events: EventBroker = Depends(get_event_broker),
    phone: bool = Depends(is_phone_app),
) -> Photo:
    return value_service.patch_values(db, photo_id, body, actor=actor, events=events, allow_reedit=not phone)
