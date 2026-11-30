"""#37 사진 조회 — GET /photos/{id} · GET /cases/{id}/photos · GET /photos/{id}/image (휴대폰 · 관리 둘 다)."""
from __future__ import annotations

import hashlib
import io

from PIL import Image
import pytest

from tests.test_photos import FAKE_JPEG, _new_case, _upload, env  # noqa: F401  (env는 fixture)

ADMIN = "/api/admin/v1"
PHOTO_KEYS = {"id", "case_id", "unit_index", "item_key", "reader", "status", "sha256", "stored_name",
              "uploaded_by", "uploaded_at", "values", "warnings", "error", "read_ms"}


def _synthetic_jpeg(size=(1200, 800)) -> bytes:
    """가짜 사진: 단색 JPEG (실제 사진 아님)."""
    buf = io.BytesIO()
    Image.new("RGB", size, (120, 140, 160)).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.mark.parametrize("prefix", ["/api/v1", ADMIN])
def test_get_photo_and_case_list(env, prefix: str) -> None:
    mobile, admin, _ = env
    client = mobile if prefix == "/api/v1" else admin
    case_id = _new_case(mobile)
    old = _upload(mobile, case_id, item_key="prec_1").json()
    new = _upload(mobile, case_id, item_key="prec_1").json()  # 다시 찍기 → old는 deleted
    cert = _upload(mobile, case_id, item_key="cert").json()

    res = client.get(f"{prefix}/photos/{new['id']}")
    assert res.status_code == 200 and set(res.json()) == PHOTO_KEYS
    assert res.json() == new
    assert client.get(f"{prefix}/photos/{old['id']}").json()["status"] == "deleted"

    listed = client.get(f"{prefix}/cases/{case_id}/photos")
    assert listed.status_code == 200 and set(listed.json()) == {"items"}
    assert [p["id"] for p in listed.json()["items"]] == [new["id"], cert["id"]]


@pytest.mark.parametrize("path", ["/photos/ph_999", "/photos/xx_1", "/cases/case_999/photos", "/photos/ph_999/image"])
def test_not_found(env, path: str) -> None:
    mobile, _, _ = env
    res = mobile.get(f"/api/v1{path}")
    assert res.status_code == 404 and res.json()["error"]["code"] == "NOT_FOUND"


def test_image_variants_keep_original(env) -> None:
    mobile, admin, storage_dir = env
    case_id = _new_case(mobile)
    data = _synthetic_jpeg()
    photo = _upload(mobile, case_id, data=data).json()
    url = f"/api/v1/photos/{photo['id']}/image"

    original = mobile.get(url, params={"variant": "original"})
    assert original.status_code == 200 and original.headers["content-type"] == "image/jpeg"
    assert original.content == data
    assert mobile.get(url, params={"variant": "rotated"}).content == data  # 회전 사본이 아직 없으면 원본

    thumb = mobile.get(url)  # 기본 thumb
    assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/jpeg"
    with Image.open(io.BytesIO(thumb.content)) as img:
        assert max(img.size) == 320
    made = list((storage_dir / "derived").rglob("*_thumb.jpg"))
    assert len(made) == 1
    assert admin.get(f"{ADMIN}/photos/{photo['id']}/image").content == thumb.content  # 다시 쓴다
    assert len(list((storage_dir / "derived").rglob("*_thumb.jpg"))) == 1

    stored = next((storage_dir / "originals").rglob(photo["stored_name"]))
    assert hashlib.sha256(stored.read_bytes()).hexdigest() == photo["sha256"]  # 원본 그대로


def test_thumb_of_unreadable_image_falls_back_to_original(env) -> None:
    mobile, _, _ = env
    photo = _upload(mobile, _new_case(mobile)).json()  # FAKE_JPEG: 머리만 JPEG, Pillow는 못 연다
    res = mobile.get(f"/api/v1/photos/{photo['id']}/image")
    assert res.status_code == 200 and res.content == FAKE_JPEG


def test_bad_variant_400(env) -> None:
    mobile, _, _ = env
    photo = _upload(mobile, _new_case(mobile)).json()
    res = mobile.get(f"/api/v1/photos/{photo['id']}/image", params={"variant": "big"})
    assert res.status_code == 400 and res.json()["error"]["code"] == "VALIDATION"


def test_openapi_documents_query_routes(env) -> None:
    mobile, admin, _ = env
    for client, prefix in ((mobile, "/api/v1"), (admin, ADMIN)):
        paths = client.get("/openapi.json").json()["paths"]
        assert "get" in paths[f"{prefix}/photos/{{photo_id}}"]
        assert "get" in paths[f"{prefix}/cases/{{case_id}}/photos"]
        image = paths[f"{prefix}/photos/{{photo_id}}/image"]["get"]
        assert "image/jpeg" in image["responses"]["200"]["content"]
        variant = next(p for p in image["parameters"] if p["name"] == "variant")
        assert variant["schema"]["enum"] == ["original", "rotated", "thumb"] and variant["schema"]["default"] == "thumb"
