"""#36 판독 연결 — 업로드 → 판독 큐 → DB 저장 → SSE, 재시작 때 다시 판독, 관리 설정 연결.

실제 판독 큐(별도 프로세스) + 가짜 모듈(ktl_contract.fakes)로 끝까지 돌린다.
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import json
import sqlite3
import time
import uuid

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest

from app.main import create_admin_app, create_mobile_app
from app.models import BASE_DIR, create_session_factory, load_settings
from app.services.reading import saving_listener
from app.worker import ReadOutcome
from tests.test_photos import (  # noqa: F401  (env는 fixture)
    ADMIN_HEADERS,
    CATEGORIES_YAML,
    _make_writable,
    _new_case,
    _upload,
    env,
)

ADMIN = "/api/admin/v1"


def _db_path(client: TestClient) -> str:
    return str(client.app.state.settings.database_url).removeprefix("sqlite:///")


def _wait_photo(client: TestClient, photo_id: str, statuses=("done", "failed"), timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        photo = _db_photo(client, photo_id)
        if photo["status"] in statuses:
            return photo
        time.sleep(0.05)
    raise AssertionError(f"{photo_id}가 {timeout}초 안에 {statuses}가 되지 않음")


def _db_photo(client: TestClient, photo_id: str) -> dict:
    # GET /photos/{id}는 #37 — 그 전까지 DB에서 직접 확인
    with sqlite3.connect(_db_path(client)) as con:
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT * FROM photos WHERE id = ?", (int(photo_id.removeprefix("ph_")),)).fetchone()
    return {"status": row["status"], "values": json.loads(row["values"]), "error": row["error"]}


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KTL_ADMIN_SIDECAR", "0")
    monkeypatch.setenv("KTL_MODULES", "fake")  # 작업 프로세스(spawn)도 물려받는다
    monkeypatch.setenv("KTL_READ_WORKERS", "1")
    monkeypatch.setenv("KTL_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("KTL_DATABASE_URL", f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    monkeypatch.setenv("KTL_CATEGORIES_PATH", str(CATEGORIES_YAML))
    command.upgrade(Config(str(BASE_DIR / "alembic.ini")), "head")


@pytest.fixture()
def live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, TestClient, list]]:
    """실제 판독 큐를 앱이 직접 띄우는 환경 (서버를 그대로 켠 것과 같음). 보낸 SSE를 모은다."""
    _prepare(tmp_path, monkeypatch)
    yield from _serve(tmp_path)


def _serve(tmp_path: Path) -> Iterator[tuple[TestClient, TestClient, list]]:
    settings = load_settings()
    mobile_app = create_mobile_app(settings)
    sent: list[tuple[str, dict, float]] = []
    broker = mobile_app.state.event_broker
    original = broker.publish
    broker.publish = lambda name, data: (sent.append((name, data, time.monotonic())), original(name, data))
    with TestClient(mobile_app) as mobile, TestClient(
        create_admin_app(settings, mobile_app.state.read_queue, broker),
        client=("127.0.0.1", 50000),
        headers=ADMIN_HEADERS,
    ) as admin:
        yield mobile, admin, sent
    _make_writable(tmp_path / "storage")


def test_upload_read_confirm_export_end_to_end(live) -> None:
    """완료 기준: 가짜 모듈로 queued → reading → done, 값이 DB에, 1초 안에 SSE, 확정 → CSV에 값."""
    _, admin, sent = live
    case_id = admin.post(f"{ADMIN}/cases", json={"receipt_no": "26-000123-01", "category": "sampling", "unit_count": 1}).json()["id"]
    up = _upload(admin, case_id, item_key="prec_1", prefix=ADMIN)
    assert up.status_code == 202 and up.json()["status"] == "queued"
    photo_id = up.json()["id"]

    photo = _wait_photo(admin, photo_id)
    assert photo["status"] == "done", photo
    assert {v["key"] for v in photo["values"]} == {"flow", "reading_no"}
    assert next(v for v in photo["values"] if v["key"] == "flow")["value"] == "1.002"

    mine = [(n, d["status"] if "status" in d else None, t) for n, d, t in sent if d.get("photo_id") == photo_id]
    assert [s for n, s, _ in mine if n == "photo.status"] == ["queued", "reading", "done"]
    done_at = next(t for n, s, t in mine if s == "done")
    values_at = next(t for n, _, t in mine if n == "photo.values")
    assert values_at - done_at < 1.0

    patch = admin.patch(
        f"{ADMIN}/photos/{photo_id}/values",
        json={"values": [{"key": v["key"], "value": v["value"]} for v in photo["values"]], "confirm": True},
    )
    assert patch.status_code == 200, patch.text
    assert sum(1 for n, d, _ in sent if n == "photo.values" and d["photo_id"] == photo_id) == 2  # 판독 완료 · 값 수정

    ex = admin.post(f"{ADMIN}/cases/{case_id}/exports", json={"kind": "photo_values", "format": "csv"})
    assert ex.status_code == 202, ex.text
    csv_text = admin.get(f"{ADMIN}/exports/{ex.json()['id']}/download").content.decode("cp949")
    assert "1.002" in csv_text.splitlines()[-1]
    assert ("export.done", {"id": ex.json()["id"], "case_id": case_id, "status": "done"}) in [(n, d) for n, d, _ in sent]


def test_reader_none_is_done_without_reading(live) -> None:
    _, admin, _ = live
    case_id = admin.post(f"{ADMIN}/cases", json={"receipt_no": "26-000123-01", "category": "sampling", "unit_count": 1}).json()["id"]
    photo_id = _upload(admin, case_id, item_key="plate", prefix=ADMIN).json()["id"]
    assert _wait_photo(admin, photo_id, timeout=5) == {"status": "done", "values": [], "error": None}


def test_settings_apply_to_next_read_without_restart(live) -> None:
    """완료 기준(댓글): 신뢰도 기준을 올리면 다음 판독부터 그 아래 값이 needs_check."""
    _, admin, _ = live
    settings = admin.get(f"{ADMIN}/settings").json()
    assert admin.put(f"{ADMIN}/settings", json={**settings, "confidence_threshold": 0.96}).status_code == 200
    case_id = admin.post(f"{ADMIN}/cases", json={"receipt_no": "26-000123-01", "category": "sampling", "unit_count": 1}).json()["id"]
    photo = _wait_photo(admin, _upload(admin, case_id, item_key="prec_1", prefix=ADMIN).json()["id"])
    flow = next(v for v in photo["values"] if v["key"] == "flow")
    assert flow["confidence"] == 0.95 and flow["status"] == "needs_check"


def test_pending_photos_are_read_after_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """완료 기준: 서버를 껐다 켜도 queued · reading 사진이 다시 판독된다."""
    _prepare(tmp_path, monkeypatch)
    gen = _serve(tmp_path)
    mobile, admin, _ = next(gen)
    case_id = admin.post(f"{ADMIN}/cases", json={"receipt_no": "26-000123-01", "category": "sampling", "unit_count": 1}).json()["id"]
    # 큐에 넣지 않은 채 끈 것처럼: 업로드만 하고 큐를 우회해 queued · reading으로 남긴다
    queue = mobile.app.state.read_queue
    monkeypatch.setattr(queue, "submit", lambda job: None)
    first = _upload(admin, case_id, item_key="prec_1", prefix=ADMIN).json()["id"]
    second = _upload(admin, case_id, item_key="cert", prefix=ADMIN).json()["id"]
    with sqlite3.connect(_db_path(admin)) as con:
        con.execute("UPDATE photos SET status = 'reading' WHERE id = ?", (int(second.removeprefix("ph_")),))
    next(gen, None)  # 서버 끔

    gen = _serve(tmp_path)  # 다시 켬
    _, admin, _ = next(gen)
    try:
        assert _wait_photo(admin, first)["status"] == "done"
        assert _wait_photo(admin, second)["status"] == "done"
    finally:
        next(gen, None)


def test_retaken_photo_is_not_revived_by_late_result(env, tmp_path: Path) -> None:
    """완료 기준: 판독 도중 다시 찍은 사진은 늦게 온 판독 결과로 되살아나지 않고, SSE도 나가지 않는다."""
    mobile, _, _ = env
    case_id = _new_case(mobile)
    old = _upload(mobile, case_id, item_key="prec_1").json()["id"]
    new = _upload(mobile, case_id, item_key="prec_1").json()["id"]  # 같은 칸 다시 찍기 → old는 deleted
    jobs = {job.photo_id: job for job in mobile.app.state.read_queue.jobs}

    forwarded: list[str] = []
    listener = saving_listener(
        create_session_factory(str(mobile.app.state.settings.database_url)),
        lambda job, outcome: forwarded.append(f"{outcome.photo_id}:{outcome.status}"),
    )
    listener(jobs[old], ReadOutcome(old, "reading"))
    listener(jobs[old], ReadOutcome(old, "done", values=[{"key": "flow", "value": "9.9", "status": "auto"}]))
    listener(jobs[new], ReadOutcome(new, "done", values=[{"key": "flow", "value": "1.0", "status": "auto"}]))

    assert _db_photo(mobile, old)["status"] == "deleted" and _db_photo(mobile, old)["values"] == []
    assert _db_photo(mobile, new)["status"] == "done"
    assert forwarded == [f"{new}:done"]


def test_job_carries_current_settings_and_reader(env) -> None:
    mobile, admin, _ = env
    settings = admin.get(f"{ADMIN}/settings").json()
    admin.put(f"{ADMIN}/settings", json={**settings, "confidence_threshold": 0.9, "read_timeout_s": 45})
    case_id = _new_case(mobile)
    _upload(mobile, case_id, item_key="prec_1")
    _upload(mobile, case_id, item_key="plate")
    flow, plate = mobile.app.state.read_queue.jobs
    assert (flow.reader, flow.expected_keys, flow.case_id, flow.unit_index) == ("flowmeter", ("flow",), case_id, 1)
    assert (flow.timeout, flow.confidence_threshold) == (45.0, 0.9)
    assert plate.reader is None  # reader: none


def test_export_default_encoding_and_reopen_events(env, monkeypatch: pytest.MonkeyPatch) -> None:
    mobile, admin, _ = env
    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(admin.app.state.event_broker, "publish", lambda name, data: sent.append((name, data)))
    settings = admin.get(f"{ADMIN}/settings").json()
    admin.put(f"{ADMIN}/settings", json={**settings, "export_encoding": "utf-8"})
    case_id = _new_case(mobile)

    ex = admin.post(f"{ADMIN}/cases/{case_id}/exports", json={"kind": "photo_values", "format": "csv"}).json()
    assert ex["file_name"].endswith(".csv")
    url = _db_path(admin)
    with sqlite3.connect(url) as con:
        assert con.execute("SELECT encoding FROM exports").fetchone() == ("utf-8",)
    explicit = admin.post(
        f"{ADMIN}/cases/{case_id}/exports", json={"kind": "photo_values", "format": "csv", "encoding": "cp949"}
    )
    assert explicit.status_code == 202
    with sqlite3.connect(url) as con:
        assert con.execute("SELECT encoding FROM exports ORDER BY id DESC").fetchone() == ("cp949",)

    with sqlite3.connect(url) as con:
        con.execute("UPDATE cases SET status = 'completed'")
    assert admin.post(f"{ADMIN}/cases/{case_id}/reopen", json={"reason": "값 다시 확인"}).status_code == 200
    assert ("case.updated", {"case_id": case_id}) in sent
    assert [n for n, _ in sent].count("export.done") == 2


def test_upload_publishes_queued_status(env, monkeypatch: pytest.MonkeyPatch) -> None:
    mobile, _, _ = env
    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(mobile.app.state.event_broker, "publish", lambda name, data: sent.append((name, data)))
    case_id = _new_case(mobile)
    photo_id = _upload(mobile, case_id, upload_id=str(uuid.uuid4())).json()["id"]
    assert sent[-1] == (
        "photo.status",
        {"photo_id": photo_id, "case_id": case_id, "unit_index": 1, "item_key": "prec_1", "status": "queued"},
    )
