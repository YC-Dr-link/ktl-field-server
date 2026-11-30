"""#40 원래 파일명 · 촬영 시각 보존 → 내보내기 photo_first = 가장 이른 촬영 시각 14자리.

사진 · 파일명 · 시각은 모두 가짜 (테스트 안에서 만든다).
"""
from __future__ import annotations

from datetime import datetime
import io
import random
import uuid

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.api.errors import ApiError
from app.services.taken import name_time, parse_origin
from tests.test_exports import _download, _export
from tests.test_photos import FAKE_JPEG, _new_case, env  # noqa: F401  (env는 fixture)

ITEMS = ["cert", "plate", "prec_1"]  # tests/fixtures/synthetic/categories.yaml 시료채취 칸


def _send(client: TestClient, case_id: str, item: str, data: bytes = FAKE_JPEG, unit: int = 1, **form: str):
    return client.post(
        f"/api/v1/cases/{case_id}/photos",
        files={"file": ("blob", data, "image/jpeg")},
        data={"unit_index": str(unit), "item_key": item, "client_upload_id": str(uuid.uuid4()), **form},
    )


def _first_cell(mobile: TestClient, admin: TestClient, case_id: str) -> str:
    # photo_first는 값이 아니라 확정과 상관없이 나온다
    res = _export(admin, case_id, encoding="utf-8")
    assert res.status_code == 202, res.text
    return _download(admin, res.json()["id"]).decode("utf-8").splitlines()[1].split(",")[0]


def _jpeg_with_exif(when: str) -> bytes:
    img, exif = Image.new("RGB", (8, 8)), Image.Exif()
    exif.get_ifd(0x8769)[0x9003] = when  # DateTimeOriginal
    out = io.BytesIO()
    img.save(out, format="JPEG", exif=exif)
    return out.getvalue()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("20260609_173001.jpg", "20260609173001"),
        ("IMG_20260609173001.jpg", "20260609173001"),
        ("가짜_20260609_173001_123.jpg", "20260609173001"),
        ("20261399_999999.jpg", None),  # 날짜가 아님
        ("IMG_0001.jpg", None),
        (None, None),
    ],
)
def test_name_time(name, expected) -> None:
    when = name_time(name)
    assert (when.strftime("%Y%m%d%H%M%S") if when else None) == expected


def test_parse_origin_strips_path_and_rejects_bad_fields() -> None:
    name, when, kind = parse_origin("C:\\fakepath\\20260609_173001.jpg", "2026-06-09T17:30:01+09:00", "file")
    assert (name, kind) == ("20260609_173001.jpg", "file")
    assert when == datetime.fromisoformat("2026-06-09T17:30:01+09:00")
    for bad in [("a\x00.jpg", None, None), (None, "어제", "file"), (None, "2026-06-09T17:30:01", None),
                (None, None, "file"), (None, "2026-06-09T17:30:01", "exif")]:
        with pytest.raises(ApiError) as err:
            parse_origin(*bad)
        assert err.value.status_code == 400


def test_upload_keeps_original_name_and_taken_time(env) -> None:
    mobile, _, _ = env
    case_id = _new_case(mobile)
    by_name = _send(mobile, case_id, "cert", original_name="20260609_173001.jpg").json()
    assert (by_name["original_name"], by_name["taken_at_kind"]) == ("20260609_173001.jpg", "filename")
    assert by_name["taken_at"].startswith("2026-06-09T17:30:01")
    assert by_name["stored_name"] != "20260609_173001.jpg"  # 저장 이름은 서버 규칙 그대로

    # EXIF가 있으면 파일명보다 먼저
    exif = _send(mobile, case_id, "plate", _jpeg_with_exif("2026:06:08 09:10:11"),
                 original_name="20260609_173001.jpg").json()
    assert (exif["taken_at_kind"], exif["taken_at"][:19]) == ("exif", "2026-06-08T09:10:11")

    plain = _send(mobile, case_id, "prec_1").json()  # 아무것도 안 보내면 받은 시각
    assert (plain["original_name"], plain["taken_at_kind"], plain["taken_at"]) == (None, "upload", plain["uploaded_at"])
    assert _send(mobile, case_id, "prec_1", taken_at="어제", taken_at_kind="file").status_code == 400


def test_photo_first_is_earliest_taken_time_regardless_of_upload_order(env) -> None:
    mobile, admin, _ = env
    names = {"cert": "20260609_172950.jpg", "plate": "20260609_172829.jpg", "prec_1": "20260609_173001.jpg"}
    cells = set()
    for seed in range(2):  # 같은 세트를 순서를 섞어 두 번
        case_id = _new_case(mobile)
        order = ITEMS[:]
        random.Random(seed).shuffle(order)
        for item in order:
            assert _send(mobile, case_id, item, original_name=names[item]).status_code == 202
        cells.add(_first_cell(mobile, admin, case_id))
    assert cells == {"20260609172829"}  # 가장 이른 촬영(형식승인표), 연구원 예시처럼 14자리


def test_camera_upload_uses_device_time(env) -> None:
    mobile, admin, _ = env
    case_id = _new_case(mobile)
    shot = "2026-06-09T08:00:05+09:00"
    photo = _send(mobile, case_id, "cert", taken_at=shot, taken_at_kind="shot").json()
    assert (photo["original_name"], photo["taken_at_kind"]) == (None, "shot")
    _send(mobile, case_id, "plate", original_name="IMG_0001.jpg")  # 시각 없는 이름 → 받은 시각 (더 늦음)
    assert _first_cell(mobile, admin, case_id) == datetime.fromisoformat(shot).astimezone().strftime("%Y%m%d%H%M%S")


def test_photo_first_falls_back_to_original_name_then_stored_name(env) -> None:
    mobile, admin, _ = env
    case_id = _new_case(mobile)
    _send(mobile, case_id, "cert", original_name="IMG_0001.jpg")
    assert _first_cell(mobile, admin, case_id) == "IMG_0001.jpg"
    other = _new_case(mobile)
    stored = _send(mobile, other, "cert").json()["stored_name"]
    assert _first_cell(mobile, admin, other) == stored
