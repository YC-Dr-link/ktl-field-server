"""사진 업로드·조회·수정 라우터 (§2.3)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.api.deps import get_actor, get_category_lookup, get_event_broker, get_settings
from app.api.schemas import Photo, PhotoDelete, PhotoList, ValuesPatch
from app.models import ServerSettings, get_db
from app.services import photo_actions, photo_query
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
        actor=actor,
        read_queue=request.app.state.read_queue,
        events=events,
    )


@router.get("/cases/{case_id}/photos", response_model=PhotoList, summary="건의 사진 목록")
def list_photos(case_id: str, db: Session = Depends(get_db)) -> PhotoList:
    return PhotoList(items=photo_query.list_photos(db, case_id))


@router.get(
    "/photos/{photo_id}", response_model=Photo, summary="판독 상태·값·경고", responses={404: {"description": "없는 사진"}}
)
def get_photo(photo_id: str, db: Session = Depends(get_db)) -> Photo:
    return photo_query.get_photo(db, photo_id)


@router.delete(
    "/photos/{photo_id}",
    status_code=204,
    response_class=Response,
    summary="다시 찍기 (소프트 삭제)",
    responses={204: {"description": "삭제됨"}, 404: {"description": "없는 사진"}, 409: {"description": "완료된 건"}},
)
def delete_photo(
    photo_id: str,
    body: PhotoDelete,
    db: Session = Depends(get_db),
    actor: str = Depends(get_actor),
    events: EventBroker = Depends(get_event_broker),
) -> Response:
    photo_actions.delete_photo(db, photo_id, body.reason, actor=actor, events=events)
    return Response(status_code=204)


@router.post(
    "/photos/{photo_id}/retry",
    response_model=Photo,
    status_code=202,
    summary="실패한 판독 다시",
    responses={202: {"description": "다시 queued"}, 400: {"description": "실패한 사진이 아님"}, 409: {"description": "완료된 건"}},
)
def retry_photo(
    request: Request,
    photo_id: str,
    db: Session = Depends(get_db),
    settings: ServerSettings = Depends(get_settings),
    lookup: CategoryLookup = Depends(get_category_lookup),
    actor: str = Depends(get_actor),
    events: EventBroker = Depends(get_event_broker),
) -> Photo:
    return photo_actions.retry_photo(
        db, settings.storage_dir, photo_id, lookup, actor=actor, read_queue=request.app.state.read_queue, events=events
    )


@router.get(
    "/photos/{photo_id}/image",
    response_class=FileResponse,
    summary="이미지",
    responses={200: {"description": "JPEG", "content": {"image/jpeg": {"schema": {"type": "string", "format": "binary"}}}}},
)
def get_photo_image(
    photo_id: str,
    variant: photo_query.Variant = Query(default="thumb"),
    db: Session = Depends(get_db),
    settings: ServerSettings = Depends(get_settings),
) -> FileResponse:
    path, media_type = photo_query.image_file(db, settings.storage_dir, photo_id, variant)
    return FileResponse(path, media_type=media_type)


@router.patch(
    "/photos/{photo_id}/values",
    response_model=Photo,
    summary="값 수정·확정. 바꾼 값은 reason 필수",
    responses={400: {"description": "사유 없는 수정 · 확인 필요 값 미처리 확정"}, 409: {"description": "완료된 건 · 확정된 값 재확정"}},
)
def patch_photo_values(
    photo_id: str,
    body: ValuesPatch,
    db: Session = Depends(get_db),
    actor: str = Depends(get_actor),
    events: EventBroker = Depends(get_event_broker),
) -> Photo:
    return value_service.patch_values(db, photo_id, body, actor=actor, events=events)
