"""Детерминированный анализ качества фото сразу после загрузки (TZ-NextLife-UI-N2 §4 V6, R4).

Каждое замечание — код + русский текст (единый источник QUALITY_HINTS):
код выбирает значок-бейдж на самой фотографии в UI, текст уходит во
всплывающую подсказку. Поворот (EXIF), тёмный снимок, мелкий снимок,
размытие. Чистый PIL — без внешнего VLM-endpoint, полностью детерминировано.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageFilter

from nextlife.media.profiles import compute_upload_photo_requirements

# Средний уровень яркости (0-255) ниже порога -> «Снимок тёмный».
DARK_MEAN_LUMINANCE = 35
# Дисперсия карты рёбер меньше порога -> «Снимок размыт».
BLUR_EDGE_VARIANCE = 40.0

# Код качества -> русский текст замечания. Единственный источник: запись
# в vlm_verdict["hints"], значки-бейджи UI и нормализация legacy-записей.
QUALITY_HINTS: dict[str, str] = {
    "rotated": "Фото повёрнуто — используйте «Выровнять»",
    "dark": "Снимок тёмный",
    "small": "Снимок мелкий — загрузите крупнее",
    "blurry": "Снимок размыт",
}
# Текст -> код: для legacy-записей vlm_verdict["hints"] (list[str]).
_LEGACY_MSG_TO_CODE: dict[str, str] = {msg: code for code, msg in QUALITY_HINTS.items()}
# Legacy-запись с неизвестным текстом — обобщённый значок «внимание».
LEGACY_FALLBACK_CODE = "issue"


def _min_side_threshold() -> int:
    return compute_upload_photo_requirements().min_short_side


def _mean_luminance(img: Image.Image) -> float:
    hist = img.convert("L").histogram()
    total = sum(hist)
    if total == 0:
        return 0.0
    return sum(i * count for i, count in enumerate(hist)) / total


def _edge_variance(img: Image.Image) -> float:
    hist = img.convert("L").filter(ImageFilter.FIND_EDGES).histogram()
    total = sum(hist) or 1
    mean = sum(i * count for i, count in enumerate(hist)) / total
    return sum(count * (i - mean) ** 2 for i, count in enumerate(hist)) / total


def analyze_photo_quality(path: Path | str) -> list[dict[str, str]]:
    """Замечания о качестве файла фото. Пустой список — замечаний нет.

    Каждое замечание — ``{"code", "msg"}``: код выбирает значок-бейдж на
    фотографии в UI, msg — текст всплывающей подсказки к нему.
    """
    try:
        with Image.open(path) as img:
            hints: list[dict[str, str]] = []
            # EXIF orientation 2-8: снимок повёрнут/отзеркален относительно кадра.
            if img.getexif().get(0x0112) in (2, 3, 4, 5, 6, 7, 8):
                hints.append({"code": "rotated", "msg": QUALITY_HINTS["rotated"]})
            if _mean_luminance(img) < DARK_MEAN_LUMINANCE:
                hints.append({"code": "dark", "msg": QUALITY_HINTS["dark"]})
            if min(img.size) < _min_side_threshold():
                hints.append({"code": "small", "msg": QUALITY_HINTS["small"]})
            if _edge_variance(img) < BLUR_EDGE_VARIANCE:
                hints.append({"code": "blurry", "msg": QUALITY_HINTS["blurry"]})
            return hints
    except Exception:  # noqa: BLE001
        # Нечитаемый файл — это кейс битого фото (P-E05), не подсказки.
        return []


def normalize_quality_hints(raw: object) -> list[dict[str, str]]:
    """vlm_verdict["hints"] -> [{code, msg}]; строки — legacy-записи БД."""
    if not isinstance(raw, list):
        return []
    normalized: list[dict[str, str]] = []
    for entry in raw:
        if isinstance(entry, dict):
            code = str(entry.get("code") or LEGACY_FALLBACK_CODE)
            msg = str(entry.get("msg") or QUALITY_HINTS.get(code, ""))
            normalized.append({"code": code, "msg": msg})
        elif isinstance(entry, str):
            normalized.append({
                "code": _LEGACY_MSG_TO_CODE.get(entry, LEGACY_FALLBACK_CODE),
                "msg": entry,
            })
    return normalized
