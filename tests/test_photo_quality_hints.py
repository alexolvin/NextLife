"""Значки качества фото (TZ-NextLife-UI-N2 §4 V6, R4).

analyze_photo_quality возвращает {"code", "msg": ...}: код выбирает
значок-бейдж на самой фотографии, msg — текст всплывающей подсказки.
normalize_quality_hints переводит legacy-записи vlm_verdict["hints"]
(list[str] старых загрузок) в тот же формат. В UI значки рисуются на
миниатюрах и слайдере; старого текстового блока «Подсказки по качеству»
больше нет.
"""

from pathlib import Path

from PIL import Image, ImageDraw
from starlette.requests import Request

from nextlife.api.routes import templates
from nextlife.media.profiles import compute_upload_photo_requirements
from nextlife.media.quality import (
    LEGACY_FALLBACK_CODE,
    QUALITY_HINTS,
    analyze_photo_quality,
    normalize_quality_hints,
)


def _sharp_pattern(path: Path, size: tuple[int, int]) -> None:
    """Светлый контрастный узор: без размытия и затемнения."""
    w, h = size
    img = Image.new("RGB", size, (235, 240, 245))
    d = ImageDraw.Draw(img)
    for x in range(0, w, 40):
        d.line((x, 0, x, h), fill=(90, 140, 200))
    d.ellipse((w // 4, h // 4, (3 * w) // 4, (3 * h) // 4), fill=(250, 220, 90))
    img.save(path)


def _codes(path: Path) -> set[str]:
    return {h["code"] for h in analyze_photo_quality(path)}


def test_analyze_dark_and_rotated(tmp_path: Path) -> None:
    """Тёмный снимок с EXIF orientation 6: коды dark + rotated, без small."""
    req = compute_upload_photo_requirements()
    p = tmp_path / "dark_rotated.jpg"
    img = Image.new("RGB", (req.min_long_side, req.min_short_side), (18, 20, 16))
    ImageDraw.Draw(img).ellipse((100, 100, 400, 300), fill=(32, 30, 26))
    exif = img.getexif()
    exif[0x0112] = 6
    img.save(p, exif=exif.tobytes())
    codes = _codes(p)
    assert "dark" in codes
    assert "rotated" in codes
    assert "small" not in codes  # размер ровно на нижней границе


def test_analyze_small(tmp_path: Path) -> None:
    """Снимок меньше порога: код small (светлый и резкий — остальных нет)."""
    req = compute_upload_photo_requirements()
    p = tmp_path / "small.jpg"
    _sharp_pattern(p, (req.min_short_side - 100, req.min_short_side - 200))
    assert _codes(p) == {"small"}


def test_analyze_clean(tmp_path: Path) -> None:
    """Нормальный снимок: список замечаний пуст."""
    req = compute_upload_photo_requirements()
    p = tmp_path / "clean.jpg"
    _sharp_pattern(p, (req.min_long_side, req.min_short_side))
    assert analyze_photo_quality(p) == []


def test_normalize_legacy_strings() -> None:
    """Строки из старых vlm_verdict записей получают коды по точному тексту."""
    legacy = [
        "Снимок тёмный",
        "Фото повёрнуто — используйте «Выровнять»",
        "Снимок размыт",
        "Снимок мелкий — загрузите крупнее",
        "какой-то неизвестный текст",
    ]
    out = normalize_quality_hints(legacy)
    assert [h["code"] for h in out] == [
        "dark", "rotated", "blurry", "small", LEGACY_FALLBACK_CODE,
    ]
    assert out[0]["msg"] == QUALITY_HINTS["dark"]
    assert out[2]["msg"] == QUALITY_HINTS["blurry"]
    assert out[4]["msg"] == "какой-то неизвестный текст"


def test_normalize_structured_passthrough() -> None:
    """Свежие записи [{code, msg}] проходят без изменений."""
    raw = [{"code": "small", "msg": "Снимок мелкий — загрузите крупнее"}]
    assert normalize_quality_hints(raw) == raw


def test_normalize_non_list() -> None:
    """Не-список (None, строка, dict) — пустой список замечаний."""
    assert normalize_quality_hints(None) == []
    assert normalize_quality_hints("строка") == []
    assert normalize_quality_hints({"code": "dark"}) == []


def _render_stock_with_photos(photos: list[dict]) -> str:
    item = {
        "code": "130",
        "title": "Test GPU",
        "status": "IN_STOCK",
        "status_badge_cls": "badge-ready",
        "description": "Desc",
        "created_at": None,
        "target_price": None,
        "target_currency": "CZK",
        "price_estimate_median": None,
        "price_estimate_low": None,
        "price_estimate_high": None,
        "price_estimate_currency": "CZK",
        "photos": photos,
        "weight_g": None,
        "packed_weight_g": None,
        "dim_l_mm": None,
        "dim_w_mm": None,
        "dim_h_mm": None,
        "shipping_policy": "STANDARD",
        "location_rack": None,
        "location_shelf": None,
        "location_box": None,
        "custom_label": None,
        "serial_number": None,
        "category": "electronics",
        "condition": "USED_GOOD",
        "defect_description": None,
    }
    req = Request({"type": "http", "method": "GET", "path": "/ui/stock/130", "headers": []})
    resp = templates.TemplateResponse(
        request=req,
        name="stock_item.html",
        context={
            "item": item,
            "it": item,
            "research": None,
            "listings": [],
            "deal": None,
            "notice": None,
            "photos": photos,
        },
    )
    return resp.body.decode("utf-8")


def test_quality_badges_render_on_photo_thumbnails() -> None:
    """Значки качества — на самих фото; текстового блока подсказок нет."""
    body = _render_stock_with_photos([
        {
            "id": "p1",
            "display_id": "p1",
            "url": "/static/test.jpg",
            "label": "Фото 1",
            "role": "ORIGINAL",
            "broken": False,
            "hints": [
                {"code": "small", "msg": "Снимок мелкий — загрузите крупнее"},
                {"code": "dark", "msg": "Снимок тёмный"},
            ],
        },
        {
            "id": "p2",
            "display_id": "p2",
            "url": "/static/test2.jpg",
            "label": "",
            "role": "PUBLISH",
            "broken": False,
            "hints": [],
        },
    ])

    # Значок на каждой проблемной фотографии, с тултип-текстом замечания.
    assert 'data-testid="photo-quality-marks"' in body
    assert 'data-quality="small"' in body
    assert 'data-quality="dark"' in body
    assert body.count('class="thumb-quality-badge"') == 2
    assert "загрузите крупнее" in body

    # Старый текстовый блок «Подсказки по качеству» удалён.
    assert 'data-testid="quality-hints"' not in body
    assert "Подсказки по качеству" not in body

    # Слот значков активного фото на слайдере (JS клонирует узлы миниатюры).
    assert 'id="slider-quality-badge"' in body