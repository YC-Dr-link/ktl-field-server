"""내보내기 photo_values · merge_raw (REQ-B1-08 · REQ-B1-09, 02-API명세.md §2.5 · §3.4).

photo_values (사진 업무: 시료채취 · 먼지)
- 기기 1대 = 1행, 칼럼 = categories.yaml `export` 순서 그대로.
- `항목.칸`(예: `prec_1.flow`) = 그 기기 · 그 항목의 현재 사진(다시 찍기로 지운 사진 제외)에서 읽은 칸 값.
  확정된 값(confirmed · edited)만 쓰고, 나머지 칸은 비워 둔 뒤 `skipped_unconfirmed`로 센다.
- `photo_first` = 그 기기 첫 사진의 저장 파일명 (값이 아니므로 확정과 상관없이 쓴다).
- 값은 기본 Claydox 입력값(환산 · 정리 후, `app/services/claydox.py`), `values=raw`면 저장값 그대로, `both`면 뒤에 저장값 칼럼을 한 벌 더.
- 머리글은 csv 기본 한국어(단위 포함), txt 기본 없음(Claydox 붙여넣기용), `header=keys`면 export key.

merge_raw (가스 · 라돈: categories.yaml `export: [merge_raw]`)
- `merge_id`로 고른 이 건의 끝난 병합 결과 표를 xlsm RAW 시트에 붙이는 배치 그대로 쓴다 (칼럼 · 행 순서 그대로).

사진 묶음 (REQ-B1-13, `include_photos`) — photo_values만
- zip = 값 파일 + `photos/`에 다시 찍기로 지우지 않은 사진의 워터마크 사본(JPEG). 원본은 읽기만 한다.
- 열 수 없는 사진은 빼고 `photos_skipped.txt`에 저장 파일명을 적는다.

- 파일은 요청 안에서 바로 만든다 (기기 수십 대 × 칼럼 수십 개라 금방 끝난다) → 응답 status는 `done`.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import csv
from dataclasses import dataclass, replace
import io
import logging
from pathlib import Path
import re
from typing import Any, BinaryIO
import zipfile

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.errors import ApiError, not_found, validation_error
from app.api.schemas import Export, ExportCreate, ExportPreview
from app.models import Case as CaseRow
from app.models import local_now
from app.models.exports import Export as ExportRow
from app.models.photos import Photo as PhotoRow
from app.services import audit, claydox
from app.services.cases import CategoryLookup, format_case_id, full_receipt_no, parse_case_id
from app.services.events import EXPORT_DONE, EventBroker
from app.services.merges import merge_raw_table
from app.services.settings import read_settings
from app.services.values import CONFIRMED
from app.services.watermark import UNREADABLE, watermarked_jpeg

logger = logging.getLogger(__name__)

EXPORT_ID_PREFIX = "ex_"
MERGE_RAW = "merge_raw"
PHOTO_FIRST = claydox.PHOTO_FIRST
PREVIEW_ROWS = 20
RECEIPT_COLUMN, RECEIPT_LABEL = "receipt_no_full", "개별접수번호"
_DELIMITERS = {"csv": ",", "txt": "\t"}  # 02 §2.5: txt는 탭 구분
_EXPORT_ID_RE = re.compile(rf"^{EXPORT_ID_PREFIX}([1-9]\d{{0,17}})$")
_UNSAFE_NAME = re.compile(r'[\\/:*?"<>|\s]')  # Windows 파일 이름에 못 쓰는 글자 · 공백


@dataclass(frozen=True)
class Table:
    columns: list[str]  # export key (오류 위치 · header=keys)
    rows: list[list[str]]
    skipped_unconfirmed: int
    labels: list[str] | None = None  # 한국어 머리글 (없으면 columns)


def format_export_id(pk: int) -> str:
    return f"{EXPORT_ID_PREFIX}{pk}"


def parse_export_id(export_id: str) -> int:
    """`ex_5` → 5. 형식이 다르면 없는 내보내기와 같게 404."""
    m = _EXPORT_ID_RE.match(export_id)
    if m is None:
        raise not_found("내보내기를 찾을 수 없습니다.")
    return int(m.group(1))


def to_export(row: ExportRow) -> Export:
    return Export(
        id=format_export_id(row.id),
        case_id=format_case_id(row.case_id),
        kind=row.kind,
        format=row.format,
        status=row.status,  # type: ignore[arg-type]
        file_name=row.file_name,
        preview=ExportPreview(**row.preview) if row.preview else None,
        skipped_unconfirmed=row.skipped_unconfirmed,
    )


def _confirmed_value(photo: PhotoRow | None, value_key: str) -> str | None:
    """사진에서 확정된 칸 값. 사진이 없거나 판독이 안 끝났거나 미확정이면 None."""
    if photo is None or photo.status != "done":
        return None
    for value in photo.values or []:
        if value.get("key") == value_key:
            return str(value.get("value") or "") if value.get("status") in CONFIRMED else None
    return None


def _parse_spec(export_spec: Sequence[str]) -> list[tuple[str, str] | None]:
    """export 칼럼마다 (항목 key, 칸 key). `photo_first`는 ("", ""), 알 수 없는 표기는 None."""
    parsed: list[tuple[str, str] | None] = []
    for column in export_spec:
        item_key, dot, value_key = column.partition(".")
        if column == PHOTO_FIRST:
            parsed.append(("", ""))
        elif dot and item_key and value_key:
            parsed.append((item_key, value_key))
        else:
            # TODO(확인 필요): categories.yaml export에 photo_first · 항목.칸 말고 다른 표기가 생기는지
            logger.warning("categories.yaml export의 알 수 없는 칼럼: %s (빈 칸으로 출력)", column)
            parsed.append(None)
    return parsed


def build_photo_table(
    export_spec: Sequence[str],
    unit_count: int,
    photos: Sequence[PhotoRow],
    rules: Sequence[Mapping[str, Any]] | None = None,
    options: Mapping[str, str] | None = None,
    values: str = "raw",
) -> Table:
    """기기마다 한 행. `photos`는 다시 찍기로 지우지 않은 사진, id 오름차순. `rules`는 export 칸마다 claydox 규칙."""
    current: dict[tuple[int, str], PhotoRow] = {}
    first_name: dict[int, str] = {}
    for photo in photos:  # id 오름차순 — 칸마다 마지막 사진이 남고, 기기마다 처음 사진 이름이 남는다
        current[(photo.unit_index, photo.item_key)] = photo
        first_name.setdefault(photo.unit_index, photo.stored_name)

    columns = _parse_spec(export_spec)
    rules = rules or [{"label": key} for key in export_spec]
    is_value = [c not in (None, ("", "")) for c in columns]
    raw_at = [i for i, v in enumerate(is_value) if v] if values == "both" else []
    rows: list[list[str]] = []
    skipped = 0
    for unit in range(1, unit_count + 1):
        stored: list[str] = []
        for column in columns:
            if column is None:
                stored.append("")
            elif column == ("", ""):
                # TODO(확인 필요): "첫 사진" = 그 기기에서 가장 먼저 올린 사진(지금) vs 촬영 항목 순서상 첫 칸 사진
                stored.append(first_name.get(unit, ""))
            else:
                value = _confirmed_value(current.get((unit, column[0])), column[1])
                if value is None:
                    skipped += 1
                stored.append(value or "")
        row = stored
        if values != "raw":
            row = [
                claydox.to_claydox(v, rule, options or {}) if v and value_col else v
                for v, value_col, rule in zip(stored, is_value, rules)
            ]
        rows.append(row + [stored[i] for i in raw_at])
    keys = list(export_spec) + [f"{export_spec[i]}:raw" for i in raw_at]
    labels = [claydox.header(r) for r in rules] + [f"{claydox.header(rules[i])}(원래값)" for i in raw_at]
    return Table(columns=keys, rows=rows, skipped_unconfirmed=skipped, labels=labels)


def with_receipt_column(table: Table, receipt_no: str, units_info: Mapping[str, Mapping[str, str]] | None) -> Table:
    """사진 업무 행 맨 앞에 개별접수번호(접수번호-세부) 칼럼 (#44). 행 순서 = 기기 1번부터.

    TODO(확인 필요): Claydox에 txt를 붙여 넣을 때 개별접수번호 칸이 맨 앞이어도 되는지 — 화면 칸 순서 확인 전
    """
    rows = [[full_receipt_no(receipt_no, units_info, n)] + row for n, row in enumerate(table.rows, start=1)]
    labels = [RECEIPT_LABEL] + (table.labels or table.columns)
    return replace(table, columns=[RECEIPT_COLUMN] + table.columns, rows=rows, labels=labels)


def _bad_merge_table(reason: str) -> ApiError:
    return validation_error({"merge_id": f"병합 결과 표 모양이 올바르지 않습니다: {reason}"}, "병합 결과를 내보낼 수 없습니다.")


def _cell(value: Any) -> str:
    """병합 결과 칸 → 파일에 쓸 글자. 빈 칸(None · NaN)은 빈 문자열, 나머지는 B-4가 준 값 그대로 문자열로."""
    # TODO(확인 필요): 숫자 칸의 소수 자릿수 · 지수 표기 · 참/거짓 표기 — 지금은 B-4가 준 값의 파이썬 문자열 그대로
    #   (1.0 → "1.0", 1e-05 → "1e-05"). RAW 시트가 기대하는 표기가 정해지면 여기서 맞춘다.
    if value is None or (isinstance(value, float) and value != value):  # NaN = pandas 빈 칸
        return ""
    if isinstance(value, (dict, list, tuple, set)):
        raise _bad_merge_table("칸에 표가 아닌 값(목록 · 사전)이 있습니다.")
    return str(value)


def build_merge_table(raw: Mapping[str, Any]) -> Table:
    """병합 결과 표 → 내보낼 표. 칼럼 · 행 순서를 바꾸지 않는다 (RAW 시트 배치 그대로).

    칸이 모자란 행은 뒤를 빈 칸으로 채우고(모듈이 끝의 빈 칸을 생략한 경우), 칸이 넘치는 행은 거부한다.
    """
    columns = [str(c) for c in raw.get("columns") or []]
    if not columns:
        raise _bad_merge_table("칼럼이 없습니다.")
    rows: list[list[str]] = []
    for line, row in enumerate(raw.get("rows") or [], start=1):
        if len(row) > len(columns):
            raise _bad_merge_table(f"{line}행의 칸 수({len(row)})가 칼럼 수({len(columns)})보다 많습니다.")
        rows.append([_cell(v) for v in row] + [""] * (len(columns) - len(row)))
    return Table(columns=columns, rows=rows, skipped_unconfirmed=0)


def header_row(table: Table, header: str) -> list[str] | None:
    """머리글 행. ko = 한국어(단위 포함), keys = export key, none = 없음."""
    if header == "none":
        return None
    return table.labels if header == "ko" and table.labels else table.columns


def render(table: Table, fmt: str, header: str = "keys") -> str:
    """CSV(쉼표) · TXT(탭). 줄바꿈은 엑셀에 맞게 CRLF."""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, delimiter=_DELIMITERS[fmt], lineterminator="\r\n")
    # TODO(확인 필요): Claydox · xlsm에 붙일 때 머리글 행이 필요한지(질문지 B-1 · B-3) — 지금 csv 기본 있음, txt 기본 없음
    head = header_row(table, header)
    if head is not None:
        writer.writerow(head)
    writer.writerows(table.rows)
    return buf.getvalue()


def _encodable(text: str, encoding: str) -> bool:
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        return False
    return True


def encode(table: Table, fmt: str, encoding: str, header: str = "keys") -> bytes:
    """파일 내용. utf-8은 BOM을 붙인다(엑셀이 한글을 바로 읽게, NFR-03).
    cp949로 못 쓰는 글자가 있으면 깨진 파일 대신 400 — 어느 기기 · 칼럼인지 알려 준다."""
    try:
        return render(table, fmt, header).encode("utf-8-sig" if encoding == "utf-8" else encoding)
    except UnicodeEncodeError:
        pass
    fields: dict[str, str] = {}
    message = f"{encoding}로 쓸 수 없는 글자가 있습니다. utf-8로 내보내세요."
    # 칸 이름 = 칼럼 이름. 병합 결과는 모듈이 칼럼 이름을 정해 겹칠 수 있으므로 겹치면 `#순번`을 붙인다
    names = [c if table.columns.count(c) == 1 else f"{c}#{i}" for i, c in enumerate(table.columns, start=1)]
    for name, column in zip(names, header_row(table, header) or []):  # 병합 결과 칼럼 이름은 모듈이 정하므로 머리글도 확인한다
        if not _encodable(column, encoding):
            fields[f"columns.{name}"] = message
    for line, row in enumerate(table.rows, start=1):  # photo_values는 기기 번호, merge_raw는 행 번호
        for name, cell in zip(names, row):
            if not _encodable(cell, encoding):
                fields[f"rows.{line}.{name}"] = message
    raise validation_error(fields, f"{encoding}로 쓸 수 없는 값이 있습니다.")


def _validate(body: ExportCreate, category: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """요청한 kind로 이 분류를 내보낼 수 있는지 확인하고 export 칼럼마다 (key, claydox 규칙)을 돌려준다."""
    fields: dict[str, str] = {}
    if body.format == "xlsx":
        fields["format"] = "xlsx는 아직 지원하지 않습니다. csv 또는 txt를 쓰세요."  # TODO(확인 필요): xlsx 담당 이슈
    if body.include_photos and body.kind != "photo_values":
        fields["include_photos"] = "사진 묶음(zip)은 사진 업무(photo_values)만 만들 수 있습니다."
    rules = claydox.column_rules(category)
    is_merge_category = any(key == MERGE_RAW for key, _ in rules)
    if body.kind == "photo_values" and (not category.get("items") or is_merge_category):
        fields["kind"] = "이 분류는 사진 업무가 아닙니다."
    if body.kind != MERGE_RAW and body.merge_id is not None:
        fields["merge_id"] = "merge_id는 kind=merge_raw일 때만 씁니다."
    if body.kind == MERGE_RAW:
        if not is_merge_category:
            fields["kind"] = "이 분류는 병합 결과(merge_raw)를 내보내지 않습니다."
        elif not body.merge_id:
            fields["merge_id"] = "내보낼 병합 결과(merge_id)를 골라야 합니다."
    if fields:
        raise validation_error(fields)
    return rules


def _watermark_text(receipt_no: str, photo: PhotoRow) -> str:
    # TODO(확인 필요): 제출용 워터마크에 넣을 문구 · 위치 — 지금은 접수번호 · 기기 번호 · 항목 key · 올린 시각 (ASCII만)
    return f"{receipt_no}  #{photo.unit_index} {photo.item_key}  {photo.uploaded_at:%Y-%m-%d %H:%M}"


def _write_zip(
    out: BinaryIO, storage_dir: Path, receipt_no: str, values_name: str, values: bytes, photos: Sequence[PhotoRow]
) -> None:
    skipped: list[str] = []
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr(values_name, values, compress_type=zipfile.ZIP_DEFLATED)
        for photo in photos:
            try:
                jpeg = watermarked_jpeg(storage_dir / photo.original_path, _watermark_text(receipt_no, photo))
            except UNREADABLE:
                logger.warning("워터마크 사본을 못 만든 사진: %s", photo.stored_name, exc_info=True)
                skipped.append(photo.stored_name)
                continue
            zf.writestr(f"photos/{Path(photo.stored_name).stem}.jpg", jpeg)  # JPEG은 이미 압축돼 있어 그대로 담는다
        if skipped:
            note = "\r\n".join(["워터마크 사본을 만들지 못해 빠진 사진 (원본은 서버에 그대로 있음)", *skipped])
            zf.writestr("photos_skipped.txt", note.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)


def _write_new(target_dir: Path, base_name: str, ext: str, write: Callable[[BinaryIO, str], None]) -> Path:
    """같은 이름이 있으면 `_2`, `_3` …을 붙여 새 파일로 쓴다 (이전 내보내기 파일을 덮어쓰지 않게). 쓰다 실패하면 지운다."""
    target_dir.mkdir(parents=True, exist_ok=True)
    for n in range(1, 1000):
        path = target_dir / (f"{base_name}{ext}" if n == 1 else f"{base_name}_{n}{ext}")
        try:
            out = open(path, "xb")
        except FileExistsError:
            continue
        try:
            with out:
                write(out, path.stem)  # zip 안 값 파일 이름이 `_2` 붙은 zip 이름과 같게
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return path
    raise RuntimeError("내보내기 파일 이름을 정하지 못했습니다")


def create_export(
    db: Session,
    storage_dir: Path,
    case_id: str,
    body: ExportCreate,
    category_lookup: CategoryLookup,
    *,
    actor: str,
    events: EventBroker | None = None,
) -> Export:
    case = db.get(CaseRow, parse_case_id(case_id))
    if case is None:
        raise not_found("접수 건을 찾을 수 없습니다.")
    category = category_lookup(case.category) or {}
    rules = _validate(body, category)

    merge_pk: int | None = None
    photos: Sequence[PhotoRow] = []
    if body.kind == MERGE_RAW:
        merge_pk, raw = merge_raw_table(db, case.id, body.merge_id or "")  # 빈 값은 _validate에서 400
        table = build_merge_table(raw)
    else:
        photos = db.scalars(
            select(PhotoRow).where(PhotoRow.case_id == case.id, PhotoRow.status != "deleted").order_by(PhotoRow.id)
        ).all()
        table = with_receipt_column(
            build_photo_table(
                [key for key, _ in rules], case.unit_count, photos, [rule for _, rule in rules],
                case.options or {}, body.values,
            ),
            case.receipt_no,
            case.units_info,
        )
    # 요청에 encoding이 없으면 관리 설정의 기본 인코딩
    encoding = body.encoding if "encoding" in body.model_fields_set else read_settings(db).export_encoding
    # txt 사진 업무 = Claydox 붙여넣기 시험용이라 머리글 없이. 병합 결과는 RAW 시트 배치 그대로라 예전처럼 머리글 있음
    header = body.header or ("none" if body.format == "txt" and body.kind != MERGE_RAW else "ko")
    data = encode(table, body.format, encoding, header)

    now = local_now()
    # 기기 1대 건이면 파일 이름도 개별접수번호. 여러 대면 행마다 다르므로 접수번호만
    receipt = full_receipt_no(case.receipt_no, case.units_info, 1) if case.unit_count == 1 else case.receipt_no
    base_name = _UNSAFE_NAME.sub("_", f"{receipt}_{category.get('label') or case.category}")
    ext, write = f".{body.format}", lambda out, _stem: out.write(data)
    if body.include_photos:
        ext, write = ".zip", lambda out, stem: _write_zip(
            out, storage_dir, case.receipt_no, f"{stem}.{body.format}", data, photos
        )
    path = _write_new(storage_dir / "exports" / format_case_id(case.id), base_name, ext, write)
    row = ExportRow(
        case_id=case.id,
        kind=body.kind,
        format=body.format,
        encoding=encoding,
        include_photos=body.include_photos,
        status="done",
        file_name=path.name,
        file_path=path.relative_to(storage_dir).as_posix(),
        preview={"columns": header_row(table, "keys" if header == "none" else header), "rows": table.rows[:PREVIEW_ROWS]},
        skipped_unconfirmed=table.skipped_unconfirmed,
        merge_id=merge_pk,
        created_by=actor,
        created_at=now,
    )
    try:
        db.add(row)
        db.flush()
        audit.record(
            db, "export.create", format_export_id(row.id), actor=actor, case_pk=case.id,
            detail={
                "kind": body.kind, "format": body.format, "file_name": row.file_name,
                "header": header, "values": body.values,
            },
        )
        db.commit()
    except BaseException:
        db.rollback()
        path.unlink(missing_ok=True)
        raise
    export = to_export(row)
    if events is not None:
        events.publish(EXPORT_DONE, {"id": export.id, "case_id": export.case_id, "status": export.status})
    return export


def get_export(db: Session, export_id: str) -> ExportRow:
    row = db.get(ExportRow, parse_export_id(export_id))
    if row is None:
        raise not_found("내보내기를 찾을 수 없습니다.")
    return row


def export_file(storage_dir: Path, row: ExportRow) -> Path:
    """내려받을 파일 경로. 아직 안 만들어졌거나 지워졌으면 404."""
    path = storage_dir / row.file_path if row.status == "done" and row.file_path else None
    if path is None or not path.is_file():
        raise not_found("내보내기 파일이 없습니다.")
    return path
