"""라우터 공용 의존성 — 앱(휴대폰·관리)마다 `app.state`에 둔 설정을 꺼낸다."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import re

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.models import ServerSettings, get_db
from app.models.auth import Tester
from app.modules import find_category
from app.services.events import EventBroker

ACTOR_HEADER = "X-KTL-Actor"
_TESTER_ID_RE = re.compile(r"^ts_([1-9]\d{0,17})$")


def get_settings(request: Request) -> ServerSettings:
    return request.app.state.settings


def get_event_broker(request: Request) -> EventBroker:
    """SSE 알림 배달부 — 휴대폰 앱과 관리 앱이 같은 것을 공유한다 (app/main.py)."""
    return request.app.state.event_broker


def is_phone_app(request: Request) -> bool:
    """휴대폰 앱이면 True — 휴대폰에 보이는 분류(phone: true)만 다룬다."""
    return bool(getattr(request.app.state, "phone_only", False))


def get_actor(request: Request, db: Session = Depends(get_db)) -> str:
    """요청한 사람 (이력·created_by용). 휴대폰은 로그인한 시험자 ID(`ts_N`).

    관리 화면은 헤더 `X-KTL-Actor: ts_N`이 있는 활성 시험자를 가리킬 때만 그 ID, 아니면 앱 기본값 `admin`
    (ktl-hub#22 C12). 관리 API는 127.0.0.1에서만 열리므로 헤더를 그대로 믿는다.
    """
    tester = getattr(request.state, "tester", None)
    if tester is not None:
        return f"ts_{tester.id}"
    header = request.headers.get(ACTOR_HEADER, "").strip()
    if not is_phone_app(request) and (m := _TESTER_ID_RE.match(header)):
        row = db.get(Tester, int(m.group(1)))
        if row is not None and row.active:
            return header
    return request.app.state.default_actor


def get_category_lookup(request: Request) -> Callable[[str], Mapping[str, Any] | None]:
    path = get_settings(request).categories_path

    def lookup(name: str) -> Mapping[str, Any] | None:
        return find_category(name, path)

    return lookup
