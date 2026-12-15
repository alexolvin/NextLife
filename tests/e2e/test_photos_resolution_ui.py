"""E2E Playwright: Фаза 1.7 — фото-интерфейс и разрешение до публикации (две ширины).

UI-check на 390×844 (мобильный) и 1366×768 (десктоп):
- hash-load: /ui/stock/{code}#photos и #listings открывают соответствующие pane;
- заголовок «Фото (WxH)» и его пересчёт при переключении слайдов;
- красное сообщение «(< 800×600)» / «(> 1920×1440)» у границ пересечения;
- жёлтый значок-маркер на миниатюре нарушающего фото (тултип: граница +
  число площадок) и его отсутствие у фото в границах;
- красная ошибка на карточке объявления + рабочая ссылка на #photos;
- нулевой горизонтальный скролл на обеих ширинах.
"""

import os
from pathlib import Path

from playwright.sync_api import sync_playwright

from nextlife.core.status import ItemStatus
from nextlife.storage.db import get_db_session
from nextlife.storage.models import Item, ItemPhoto, Listing

BASE_URL = os.environ.get("NEXTLIFE_BASE_URL", "http://127.0.0.1:8081")
# Токен читается внутри теста: на этапе импорта модуля conftest-фикстура
# ещё не установила NEXTLIFE_WEB_TOKEN для тестового сервера.
SCREENSHOT_DIR = Path(".agent/tmp/screenshots")
SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

ITEM_CODE = "999"
PHOTO_DIMS = [(640, 480), (1000, 750), (2400, 1800)]  # узкое / норма / гигантское
VIEWPORTS = [
    ("390", {"width": 390, "height": 844}, True),
    ("1366", {"width": 1366, "height": 768}, False),
]


def _seed_fixture_data() -> None:
    from decimal import Decimal

    with get_db_session() as session:
        session.query(ItemPhoto).filter(ItemPhoto.item_code == ITEM_CODE).delete()
        session.query(Listing).filter(Listing.item_code == ITEM_CODE).delete()
        session.query(Item).filter(Item.code == ITEM_CODE).delete()
        item = Item(
            code=ITEM_CODE,
            kind="SELL",
            title="Test RAM E2E",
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
            for i, (w, h) in enumerate(PHOTO_DIMS, 1)
        ]
        session.add_all(photos)
        session.flush()
        item.attrs = {"photo_order": [p.id for p in photos]}
        session.add(
            Listing(
                id="ls-e2e-1",
                item_code=ITEM_CODE,
                marketplace_key="annonce_cz",
                status="DRAFT",
                price=Decimal("1500.00"),
                price_base=Decimal("1500.00"),
                currency="CZK",
                photo_ids=["ph-1", "ph-2"],
                lang="cs",
            )
        )
        session.commit()


def _cleanup_fixture_data() -> None:
    with get_db_session() as session:
        session.query(ItemPhoto).filter(ItemPhoto.item_code == ITEM_CODE).delete()
        session.query(Listing).filter(Listing.item_code == ITEM_CODE).delete()
        session.query(Item).filter(Item.code == ITEM_CODE).delete()
        session.commit()


def _assert_no_horizontal_scroll(page, step_name: str) -> None:
    scroll_w = page.evaluate("() => document.documentElement.scrollWidth")
    client_w = page.evaluate("() => document.documentElement.clientWidth")
    assert scroll_w <= client_w + 5, (
        f"[{step_name}] Horizontal scroll violation: scrollWidth {scroll_w} > clientWidth {client_w}"
    )


def test_photos_resolution_ui_two_widths(live_server_url) -> None:
    base_url = live_server_url or BASE_URL
    token = os.environ.get("NEXTLIFE_WEB_TOKEN", "")
    _seed_fixture_data()
    lib_path = str(Path(__file__).resolve().parent.parent.parent / "lib" / "playwright_libs")
    custom_env = dict(os.environ)
    custom_env["LD_LIBRARY_PATH"] = f"{lib_path}:{custom_env.get('LD_LIBRARY_PATH', '')}".strip(":")

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, env=custom_env)
            for width_tag, viewport, is_mobile in VIEWPORTS:
                context = browser.new_context(viewport=viewport, is_mobile=is_mobile)
                page = context.new_page()
                step = f"w{width_tag}"

                # 1. Hash-load: #photos открывает панель фото сразу при загрузке.
                page.goto(f"{base_url}/ui/stock/{ITEM_CODE}?token={token}#photos", wait_until="networkidle")
                page.wait_for_selector('[data-testid="stage-photos-panel"]', state="visible", timeout=8000)

                # 2. Заголовок «Фото (WxH)» первого фото и красная граница «(< 800×600)».
                title = page.locator("#gallery-title")
                assert title.inner_text().strip() == "Фото (640×480)", title.inner_text()
                badge = page.locator("#gallery-size-error")
                assert badge.is_visible()
                assert badge.inner_text().strip() == "(< 800×600)", badge.inner_text()
                # 3. Коррекция 3: строки «Нарушают» убраны; маркер — жёлтый
                # значок на миниатюре (тултип: граница + число площадок).
                assert page.locator('[data-testid="photo-size-violations"]').count() == 0
                mark1 = page.locator('[data-testid="photo-size-mark-0"]')
                assert mark1.is_visible()
                assert mark1.get_attribute("title") == "< 800×600 · нарушают 12 площадок"
                assert page.locator('[data-testid="photo-size-mark-1"]').count() == 0
                mark3 = page.locator('[data-testid="photo-size-mark-2"]')
                assert mark3.is_visible()
                assert mark3.get_attribute("title") == "> 1920×1440 · нарушают 10 площадок"
                _assert_no_horizontal_scroll(page, f"{step} #photos")
                page.screenshot(path=str(SCREENSHOT_DIR / f"f17_photos_{width_tag}.png"))

                # 4. Переключение слайдов: заголовок и граница пересчитываются.
                page.click('[data-testid="slider-next"]')
                page.wait_for_function(
                    "() => document.getElementById('gallery-title').textContent === 'Фото (1000×750)'"
                )
                assert badge.is_hidden(), "бейдж должен скрыться у фото в границах"
                page.click('[data-testid="slider-next"]')
                page.wait_for_function(
                    "() => document.getElementById('gallery-title').textContent === 'Фото (2400×1800)'"
                )
                assert badge.inner_text().strip() == "(> 1920×1440)", badge.inner_text()
                _assert_no_horizontal_scroll(page, f"{step} slider")

                # 5. Hash-load #listings + красная ошибка на карточке + ссылка на #photos.
                page.goto(f"{base_url}/ui/stock/{ITEM_CODE}?token={token}#listings", wait_until="networkidle")
                page.wait_for_selector('[data-testid="stage-listings-panel"]', state="visible", timeout=8000)
                err = page.locator('[data-testid="listing-photo-size-error"]')
                assert err.is_visible()
                assert "Фото ph-1: 640×480 px — меньше минимума площадки 800×600 px" in err.inner_text()
                _assert_no_horizontal_scroll(page, f"{step} #listings")
                page.screenshot(path=str(SCREENSHOT_DIR / f"f17_listings_{width_tag}.png"))

                # 6. Ссылка «Исправить размеры фото» ведёт на панель фото.
                page.click('[data-testid="listing-photo-size-fix-link"]')
                page.wait_for_selector('[data-testid="stage-photos-panel"]', state="visible", timeout=8000)
                _assert_no_horizontal_scroll(page, f"{step} fix-link")

                context.close()
            browser.close()
    finally:
        _cleanup_fixture_data()
