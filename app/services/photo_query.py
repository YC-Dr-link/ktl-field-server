"""사진 조회 (#37, 02 §2.3): `GET /photos/{id}` · `GET /cases/{id}/photos` · `GET /photos/{id}/image`.

원본은 읽기만 한다. 썸네일은 처음 요청 때 `derived/`에 만들어 두고 다시 쓴다.
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.errors import not_found
from app.api.schemas import Photo
from app.models import Case as CaseRow
from app.models.photos import Photo as PhotoRow
from app.services.cases import parse_case_id
from app.services.photos import to_photo
from app.services.values import parse_photo_id
from app.worker.rotate import rotated_path

Variant = Literal["original", "rotated", "thumb"]
# TODO(확인 필요): 썸네일 크기 — 계약에 없어 칸 미리보기에 충분한 긴 변 320px로 정함
THUMB_SIDE = 320
_MEDIA_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
                ".heic": "image/heic"}


def _row(db: Session, photo_id: str) -> PhotoRow:
    row = db.get(PhotoRow, parse_photo_id(photo_id))
    if row is None:
        raise not_found("사진을 찾을 수 없습니다.")
    return row


def get_photo(db: Session, photo_id: str) -> Photo:
    """판독 상태 · 값 · 경고. 다시 찍기로 지운 사진도 `deleted` 상태로 돌려준다 (계약 상태 값에 있음)."""
    return to_photo(_row(db, photo_id))


def list_photos(db: Session, case_id: str) -> list[Photo]:
    """건의 사진 목록 (올린 순서).

    TODO(확인 필요): 다시 찍기로 지운 사진을 목록에 넣을지 — 계약에 없어 지금은 뺀다 (`GET /photos/{id}`로는 볼 수 있음)
    """
    pk = parse_case_id(case_id)
    if db.get(CaseRow, pk) is None:
        raise not_found("접수 건을 찾을 수 없습니다.")
    rows = db.scalars(
        select(PhotoRow).where(PhotoRow.case_id == pk, PhotoRow.status != "deleted").order_by(PhotoRow.id)
    )
    return [to_photo(row) for row in rows]


def image_file(db: Session, storage_dir: Path, photo_id: str, variant: Variant) -> tuple[Path, str]:
    """(파일 경로, Content-Type). rotated는 판독 때 만든 회전 사본, 없으면 원본.

    TODO(확인 필요): 원본이 JPEG가 아닐 때(PNG · HEIC) — 계약은 image/jpeg만 적혀 있어 original · rotated는 실제 형식으로,
    thumb는 Pillow가 열 수 있으면 JPEG로 만든다 (못 열면 원본 그대로).
    """
    original = storage_dir / _row(db, photo_id).original_path
    if not original.is_file():
        raise not_found("사진 파일이 없습니다.")
    path = original
    if variant == "rotated":
        rotated = rotated_path(original)
        path = rotated if rotated is not None and rotated.is_file() else original
    elif variant == "thumb":
        path = _thumbnail(original) or original
    return path, _MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")


def _thumbnail(original: Path) -> Path | None:
    rotated = rotated_path(original)
    if rotated is None:
        return None
    dest = rotated.with_name(f"{original.stem}_thumb.jpg")
    if dest.is_file():
        return dest
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        with Image.open(original) as img:
            img.draft("RGB", (THUMB_SIDE, THUMB_SIDE))  # JPEG는 줄여서 읽어 빠르게
            thumb = ImageOps.exif_transpose(img).convert("RGB")
            thumb.thumbnail((THUMB_SIDE, THUMB_SIDE))
            dest.parent.mkdir(parents=True, exist_ok=True)
            thumb.save(tmp, format="JPEG", quality=80)
        tmp.replace(dest)  # 동시에 두 번 만들어도 마지막 것이 남을 뿐
    except (UnidentifiedImageError, OSError):
        tmp.unlink(missing_ok=True)
        return None
    return dest
