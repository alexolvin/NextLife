"""Фаза 1.7 — интерфейс фото + разрешение до публикации (pytest, TestClient).

Проверяется:
- hash-router: id="photos" на панели и все pane-якоря;
- заголовок галереи «Фото (WxH)» и отсутствие span «N из 8 фото»;
- красное сообщение «(< eff_min_w×eff_min_h)» / «(> eff_max_w×eff_max_h)»
  на fixture узкого фото;
- eff_min/eff_max по каждому измерению (MAX минимальных / MIN максимальных);
- жёлтый значок-маркер на миниатюре нарушающего фото (тултип: граница
  пересечения + число нарушающих площадок), объединённый со слотом значков;
- красная ошибка на карточке объявления + ссылка на #photos.
"""

import re
from decimal import Decimal
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from tests.conftest import clean_database

from nextlife.api.main import create_app
from nextlife.api.routes import check_auth
from nextlife.api.routes_stock import _attach_photo_size_violations
from nextlife.core.status import ItemStatus
from nextlife.media.profiles import (
    MediaProfile,
    compute_effective_photo_bounds,
    photo_violates_marketplace,
)
from nextlife.storage.db import get_db_session
from nextlife.storage.models import Item, ItemPhoto, Listing

# Узкое фото — ниже eff_min 800×600 (и всех individual-минимумов).
NARROW_W, NARROW_H = 640, 480
# Норма — внутри границ всех площадок.
GOOD_W, GOOD_H = 1000, 750
# Гигантское фото — выше eff_max 1920×1440 (у 10 площадок с консервативным максимумом).
HUGE_W, HUGE_H = 2400, 1800

ITEM_CODE = "999"


@pytest.fixture
def clean_db_session() -> Session:
    with get_db_session() as session:
        clean_database(session)
        yield session
        clean_database(session)


def _make_item_with_photos(session: Session) -> Item:
    item = Item(
        code=ITEM_CODE,
        kind="SELL",
        title="Test RAM",
        category_key="electronics",
        condition_key="used",
        attrs={},
        status=ItemStatus.READY_FOR_SALE.value,
        target_price=Decimal("1500.00"),
        target_currency="CZK",
    )
    session.add(item)
    session.flush()
    photos = [
        ItemPhoto(
            id=f"ph-{i}",
            item_code=ITEM_CODE,
            role="ORIGINAL",
            path=f"item_{ITEM_CODE}/p{i}.jpg",
            sha256=f"h{i}",
            width=w,
            height=h,
            transform_log={},
            vlm_verdict={},
        )
        for i, (w, h) in enumerate(
            [(NARROW_W, NARROW_H), (GOOD_W, GOOD_H), (HUGE_W, HUGE_H)], 1
        )
    ]
    session.add_all(photos)
    session.flush()
    item.attrs = {"photo_order": [p.id for p in photos]}
    listing = Listing(
        id="ls-1",
        item_code=ITEM_CODE,
        marketplace_key="annonce_cz",
        status="DRAFT",
        price=Decimal("1500.00"),
        price_base=Decimal("1500.00"),
        currency="CZK",
        photo_ids=["ph-1", "ph-2"],
        lang="cs",
    )
    session.add(listing)
    session.commit()
    return item


def _make_client() -> TestClient:
    app = create_app()
    app.dependency_overrides[check_auth] = lambda: True
    return TestClient(app)


# --- Границы разрешения: per-dimension расчёт --------------------------------


def test_effective_bounds_real_config() -> None:
    """Реальный конфиг: eff_min = 800×600 (MAX минимумов), eff_max = 1920×1440 (MIN максимумов)."""
    bounds = compute_effective_photo_bounds()
    assert (bounds.eff_min_width, bounds.eff_min_height) == (800, 600)
    assert (bounds.eff_max_width, bounds.eff_max_height) == (1920, 1440)


def test_effective_bounds_per_dimension(tmp_path) -> None:
    """Корр. 4': eff_min — по каждому измерению MAX минимумов; eff_max — MIN максимумов.

    A: 800×600..4000×4000, B: 500×500..2000×2000 →
    eff_min = (max(800,500), max(600,500)) = 800×600;
    eff_max = (min(4000,2000), min(4000,2000)) = 2000×2000.
    """
    (tmp_path / "mp_a.yaml").write_text(
        "key: mp_a\ncapabilities:\n  post: true\n  max_photos: 8\n"
        "media:\n  verified_at: '2026-01-01'\n"
        "  min_width: 800\n  min_height: 600\n  max_width: 4000\n  max_height: 4000\n",
        encoding="utf-8",
    )
    (tmp_path / "mp_b.yaml").write_text(
        "key: mp_b\ncapabilities:\n  post: true\n  max_photos: 8\n"
        "media:\n  verified_at: '2026-01-01'\n"
        "  min_width: 500\n  min_height: 500\n  max_width: 2000\n  max_height: 2000\n",
        encoding="utf-8",
    )
    bounds = compute_effective_photo_bounds(custom_config_dir=tmp_path)
    assert (bounds.eff_min_width, bounds.eff_min_height) == (800, 600)
    assert (bounds.eff_max_width, bounds.eff_max_height) == (2000, 2000)
    assert bounds.marketplaces_checked == ["mp_a", "mp_b"]


def test_photo_violates_marketplace_unit() -> None:
    prof = MediaProfile(
        marketplace_key="mp_x",
        min_width=800,
        min_height=600,
        max_width=1920,
        max_height=1440,
    )
    assert photo_violates_marketplace(GOOD_W, GOOD_H, prof) is None
    reason_low = photo_violates_marketplace(NARROW_W, NARROW_H, prof)
    assert reason_low and "меньше минимума" in reason_low and "800×600" in reason_low
    reason_high = photo_violates_marketplace(HUGE_W, HUGE_H, prof)
    assert reason_high and "больше максимума" in reason_high and "1920×1440" in reason_high


# --- Экран предмета: заголовок, якоря, красная ошибка, строки «нарушают» -----


def test_gallery_title_hash_and_red_error(clean_db_session: Session) -> None:
    _make_item_with_photos(clean_db_session)
    html = _make_client().get(f"/ui/stock/{ITEM_CODE}").text

    # Пункт 1: якорь панели фото (hash-router #photos больше не мёртв).
    assert 'id="photos"' in html
    # Пункт 2': заголовок «Фото (WxH)» первого фото; span «N из 8 фото» убран.
    assert "Фото (640×480)" in html
    assert "из 8 фото" not in html
    # Пункт 4': красное сообщение на fixture узкого фото — «(< 800×600)».
    assert "gallery-size-error" in html
    assert "(&lt; 800×600)" in html
    # JS получает границы и размеры фото.
    assert "EFF_BOUNDS" in html
    assert "width: 640" in html


def test_listing_card_photo_size_error_and_link(clean_db_session: Session) -> None:
    _make_item_with_photos(clean_db_session)
    html = _make_client().get(f"/ui/stock/{ITEM_CODE}").text

    # Пункт 5: красная ошибка с причиной на карточке объявления (annonce_cz,
    # фото ph-1 640×480 — ниже индивидуального минимума 800×600).
    assert "listing-photo-size-error" in html
    assert "Фото ph-1: 640×480 px — меньше минимума площадки 800×600 px" in html
    # Ссылка на панель фото.
    assert 'href="#photos"' in html
    assert "listing-photo-size-fix-link" in html


def test_thumbnail_violation_marker(clean_db_session: Session) -> None:
    """Коррекция 3: строки «Нарушают» убраны; маркер — жёлтый значок на миниатюре.

    Тултип маркера — граница пересечения и число нарушающих площадок;
    на миниатюре только значок (без размеров и текста на самой метке).
    """
    _make_item_with_photos(clean_db_session)
    html = _make_client().get(f"/ui/stock/{ITEM_CODE}").text

    # Строки «Нарушают: фото N → …» из блока «Требования площадок» убраны.
    assert "photo-size-violations" not in html
    assert "Нарушают: фото" not in html
    # Фото 1 (640×480) — ниже минимума ВСЕХ 12 post-площадок.
    mark1 = re.search(r'data-testid="photo-size-mark-0"[^>]*title="([^"]*)"', html)
    assert mark1, "жёлтый маркер миниатюры фото 1 отсутствует"
    assert unescape(mark1.group(1)) == "< 800×600 · нарушают 12 площадок", mark1.group(1)
    # Пункт 4' (индивидуальные границы): 2400×1800 нарушает максимумы только
    # 10 площадок с консервативным максимумом 1920×1440.
    mark3 = re.search(r'data-testid="photo-size-mark-2"[^>]*title="([^"]*)"', html)
    assert mark3, "жёлтый маркер миниатюры фото 3 отсутствует"
    assert unescape(mark3.group(1)) == "> 1920×1440 · нарушают 10 площадок", mark3.group(1)
    # Фото 2 (1000×750) в границах всех площадок — маркера нет.
    assert "photo-size-mark-1" not in html


def test_attach_photo_size_violations_report(clean_db_session: Session) -> None:
    """Серверный отчёт: индексы, id фото и нарушители по individual-границам."""
    from nextlife.api.routes import logical_photo_entries

    _make_item_with_photos(clean_db_session)
    with get_db_session() as session:
        entries = logical_photo_entries(session, ITEM_CODE)
    report = _attach_photo_size_violations(entries)

    by_index = {row["index"]: row for row in report}
    assert set(by_index) == {1, 3}  # фото 2 — в границах всех площадок
    # Коррекция 3: данные маркера миниатюры — граница пересечения + число
    # нарушающих площадок (фото 2 без маркера — в границах всех площадок).
    assert entries[0]["size_violation"] == {"msg": "< 800×600", "count": 12}
    assert entries[2]["size_violation"] == {"msg": "> 1920×1440", "count": 10}
    assert "size_violation" not in entries[1]
    keys1 = {v["key"] for v in by_index[1]["violators"]}
    assert "annonce_cz" in keys1 and "ebay" in keys1  # 12 площадок, min ниже 640×480
    keys3 = {v["key"] for v in by_index[3]["violators"]}
    assert "annonce_cz" not in keys3 and "ebay" not in keys3  # max 4000×4000
    assert len(keys3) == 10  # консервативный максимум 1920×1440
    assert by_index[1]["display_id"] == "ph-1"
    names = {v["name"] for v in by_index[1]["violators"]}
    assert "Annonce.cz" in names and "eBay" in names
