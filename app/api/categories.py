"""분류 라우터 (§2.2 — 휴대폰 API `/categories`)."""
from __future__ import annotations

from fastapi import APIRouter, Depends

from app.api.deps import get_settings, is_phone_app
from app.api.schemas import Category, CategoryList
from app.models import ServerSettings
from app.modules import load_categories

router = APIRouter(tags=["cases"])


@router.get("/categories", response_model=CategoryList, summary="분류·촬영 항목·출력 칼럼 (categories.yaml)")
def list_categories(
    settings: ServerSettings = Depends(get_settings), phone_only: bool = Depends(is_phone_app)
) -> CategoryList:
    """categories.yaml을 JSON으로. 휴대폰 API는 phone: false(가스·라돈) 분류를 뺀다 (02 §3.4).
    관리 API는 전부 — 관리 화면이 가스·라돈 건의 분류 이름 · 항목을 보여 준다 (#43, ktl-hub#22 C2)."""
    data = load_categories(settings.categories_path)
    return CategoryList(
        items=[
            Category(
                category=c["category"],
                label=c["label"],
                options=c.get("options") or [],
                items=c.get("items") or [],
                export=c.get("export") or [],
            )
            for c in data["categories"]
            if not phone_only or c.get("phone", False)
        ]
    )
