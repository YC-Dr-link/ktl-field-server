"""사진 원래 파일명 · 촬영 시각 (#40, ktl-hub#22 C3 ↔ C10 이름: original_name · taken_at · taken_at_kind).

촬영 시각을 정하는 순서 (가장 믿을 만한 것부터):
  exif     사진 EXIF 촬영 시각 (DateTimeOriginal, 없으면 DateTime)
  filename 원래 파일명 속 `yyyymmdd_hhmmss` (워터마크 앱이 붙임 — 메신저 압축본은 EXIF가 없어 이것이 유일한 근거)
  shot     휴대폰 앱 카메라로 찍은 기기 시각 (휴대폰이 보냄)
  file     휴대폰이 보낸 파일 시각 (File.lastModified)
  upload   위가 모두 없으면 서버가 받은 시각
EXIF · 파일명 시각은 오프셋이 없어 노트북 로컬 시각으로 읽는다.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re

from PIL import Image, UnidentifiedImageError

from app.api.errors import validation_error
from app.services.text import text_problem

PHONE_KINDS = ("shot", "file")  # 휴대폰이 보낼 수 있는 종류 (C10)
MAX_NAME = 255
_NAME_TIME = re.compile(r"(?<!\d)(\d{8})_?(\d{6})(?!\d)")
_EXIF_IFD, _DATETIME_ORIGINAL, _DATETIME = 0x8769, 0x9003, 0x0132


def parse_origin(
    original_name: str | None, taken_at: str | None, taken_at_kind: str | None
) -> tuple[str | None, datetime | None, str | None]:
    """업로드 폼의 세 칸을 검사한다. 이름은 경로를 떼고, 시각은 로컬 시각으로. 틀리면 400."""
    fields: dict[str, str] = {}
    name = re.split(r"[\\/]", original_name)[-1].strip() if original_name else None
    if name and (problem := text_problem(name)):
        fields["original_name"] = problem
    elif name and len(name) > MAX_NAME:
        fields["original_name"] = f"{MAX_NAME}자 이하여야 합니다."
    when: datetime | None = None
    if taken_at:
        try:
            when = datetime.fromisoformat(taken_at.strip()).astimezone()  # 오프셋 없으면 로컬 시각
        except ValueError:
            fields["taken_at"] = "ISO 8601 시각이어야 합니다."
    if bool(taken_at) != bool(taken_at_kind):
        fields["taken_at_kind" if taken_at else "taken_at"] = "taken_at과 taken_at_kind는 같이 보내야 합니다."
    elif taken_at_kind and taken_at_kind not in PHONE_KINDS:
        fields["taken_at_kind"] = f"다음 중 하나여야 합니다: {', '.join(PHONE_KINDS)}"
    if fields:
        raise validation_error(fields)
    return name or None, when, taken_at_kind or None


def name_time(name: str | None) -> datetime | None:
    """`20260609_173001.jpg` → 2026-06-09 17:30:01 (로컬). 날짜로 안 읽히면 None."""
    for m in _NAME_TIME.finditer(name or ""):
        try:
            return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").astimezone()
        except ValueError:
            continue
    return None


def exif_time(path: Path) -> datetime | None:
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            raw = exif.get_ifd(_EXIF_IFD).get(_DATETIME_ORIGINAL) or exif.get(_DATETIME)
        return datetime.strptime(str(raw).strip(), "%Y:%m:%d %H:%M:%S").astimezone() if raw else None
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):  # 못 여는 사진 · 깨진 EXIF는 없는 것으로
        return None


def resolve(
    path: Path, name: str | None, phone_time: datetime | None, phone_kind: str | None, uploaded_at: datetime
) -> tuple[datetime, str]:
    """(촬영 시각, 종류). 위 순서대로 처음 나오는 것."""
    if when := exif_time(path):
        return when, "exif"
    if when := name_time(name):
        return when, "filename"
    if phone_time is not None and phone_kind:
        return phone_time, phone_kind
    return uploaded_at, "upload"


def first_photo_label(original_name: str | None, taken_at: datetime | None, kind: str | None, stored_name: str) -> str:
    """내보내기 `photo_first` 한 칸: 촬영 시각 14자리 `yyyymmddhhmmss`.

    받은 시각뿐(upload)이면 원래 이름 그대로, 원래 이름도 없으면 예전처럼 저장 파일명.
    TODO(확인 필요): 14자리로 낼지 원래 이름 전체로 낼지 · "첫 사진"이 어느 칸인지 (연구원 질문지 B-3)
    """
    if taken_at is not None and kind not in (None, "upload"):
        return taken_at.astimezone().strftime("%Y%m%d%H%M%S")
    return original_name or stored_name
