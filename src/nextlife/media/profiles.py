"""Marketplace media specifications and profile loader (TZ v2.0 Section IV.1)."""

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from PIL import Image
import yaml
from pydantic import BaseModel, Field

CONFIG_DIR = Path(__file__).resolve().parent.parent.parent.parent / "config"
DEFAULTS_FILE = CONFIG_DIR / "media_defaults.yaml"


class PhotoUploadValidationError(ValueError):
    """Raised when an uploaded photo violates computed marketplace requirements."""


class UploadPhotoRequirements(BaseModel):
    """Unified upload envelope computed across all publishable marketplaces."""

    min_short_side: int
    min_long_side: int
    min_file_bytes: int
    max_dimension: int
    max_file_bytes: int
    process_max_dimension: int
    marketplaces_checked: list[str] = Field(default_factory=list)


class EffectivePhotoBounds(BaseModel):
    """Пересечение границ по каждому измерению для всех post-площадок (Фаза 1.7, корр. 4').

    eff_min — по каждому измерению MAX из минимальных требований площадок;
    eff_max — по каждому измерению MIN из максимальных требований площадок.
    """

    eff_min_width: int
    eff_min_height: int
    eff_max_width: int
    eff_max_height: int
    marketplaces_checked: list[str] = Field(default_factory=list)


class MediaProfile(BaseModel):
    marketplace_key: str
    max_photos: int = 8
    min_width: int = 800
    min_height: int = 600
    max_width: int = 1920
    max_height: int = 1440
    aspect_preferred: str = "4:3"
    min_file_bytes: int = 1024
    max_file_bytes: int = 5242880  # 5MB
    upload_max_dimension: int = 8192
    upload_max_file_bytes: int = 20971520  # 20MB
    formats: list[str] = Field(default_factory=lambda: ["JPEG", "PNG"])
    source_url: str | None = None
    verified_at: str | None = None

    # DoD: If verified_at is null, variant is flagged as unverified_profile
    unverified_profile: bool = False


def load_conservative_defaults(defaults_file: Path | None = None) -> dict[str, Any]:
    """Load conservative fallback settings from config/media_defaults.yaml."""
    target = defaults_file or DEFAULTS_FILE
    if target.exists():
        try:
            data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
            return dict(data.get("media_defaults", {}))
        except Exception:
            pass
    return {
        "max_photos": 8,
        "min_width": 800,
        "min_height": 600,
        "max_width": 1920,
        "max_height": 1440,
        "aspect_preferred": "4:3",
        "min_file_bytes": 1024,
        "max_file_bytes": 5242880,
        "upload_max_dimension": 8192,
        "upload_max_file_bytes": 20971520,
        "process_max_dimension": 1600,
        "formats": ["JPEG", "PNG"],
    }


def load_marketplace_media_profile(
    marketplace_key: str,
    custom_config_dir: Path | str | None = None,
    defaults_file: Path | None = None,
) -> tuple[MediaProfile, str]:
    """Load media profile for a marketplace.

    DoD:
    - If verified_at is null, applies conservative defaults and marks unverified_profile = True.
    - Computes deterministic profile_hash for idempotent variant generation.
    """
    cfg_dir = Path(custom_config_dir) if custom_config_dir else (CONFIG_DIR / "marketplaces")
    mp_file = cfg_dir / f"{marketplace_key}.yaml"

    mp_data: dict[str, Any] = {}
    if mp_file.exists():
        try:
            mp_data = yaml.safe_load(mp_file.read_text(encoding="utf-8")) or {}
        except Exception:
            mp_data = {}

    defaults = load_conservative_defaults(defaults_file=defaults_file)
    media_sec = mp_data.get("media") or {}
    verified_at = media_sec.get("verified_at")
    source_url = media_sec.get("source_url")

    # If verified_at is null, fallback to conservative profile
    is_unverified = verified_at is None

    def _val(key: str, fallback: Any) -> Any:
        raw = None if is_unverified else media_sec.get(key)
        return defaults.get(key, fallback) if raw is None else raw

    profile = MediaProfile(
        marketplace_key=marketplace_key,
        max_photos=int(_val("max_photos", 8)),
        min_width=int(_val("min_width", 800)),
        min_height=int(_val("min_height", 600)),
        max_width=int(_val("max_width", 1920)),
        max_height=int(_val("max_height", 1440)),
        aspect_preferred=str(_val("aspect_preferred", "4:3")),
        min_file_bytes=int(_val("min_file_bytes", 1024)),
        max_file_bytes=int(_val("max_file_bytes", 5242880)),
        upload_max_dimension=int(_val("upload_max_dimension", 8192)),
        upload_max_file_bytes=int(_val("upload_max_file_bytes", 20971520)),
        formats=list(_val("formats", ["JPEG", "PNG"]) or ["JPEG", "PNG"]),
        source_url=source_url,
        verified_at=None if is_unverified else str(verified_at),
        unverified_profile=is_unverified,
    )

    # Compute deterministic profile hash
    canonical = json.dumps(profile.model_dump(), sort_keys=True, ensure_ascii=False)
    profile_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    return profile, profile_hash


@lru_cache(maxsize=8)
def publishable_media_profiles(
    custom_config_dir: Path | str | None = None,
    defaults_file: Path | None = None,
) -> list[MediaProfile]:
    """Профили всех площадок с возможностью публикации (enabled != False, post=True).

    Единственный источник перечня площадок для расчёта требований загрузки
    и эффективных границ разрешения (Фаза 1.7). Кэшируется: конфиг не меняется
    в рантайме.
    """
    cfg_dir = Path(custom_config_dir) if custom_config_dir else (CONFIG_DIR / "marketplaces")
    profiles: list[MediaProfile] = []
    if cfg_dir.exists():
        for mp_file in sorted(cfg_dir.glob("*.yaml")):
            try:
                mp_data = yaml.safe_load(mp_file.read_text(encoding="utf-8")) or {}
            except Exception:
                continue
            if mp_data.get("enabled") is False:
                continue
            caps = mp_data.get("capabilities") or {}
            if not caps.get("post", False):
                continue
            if caps.get("max_photos") == 0:
                continue
            key = str(mp_data.get("key") or mp_file.stem)
            prof, _ = load_marketplace_media_profile(
                key,
                custom_config_dir=cfg_dir,
                defaults_file=defaults_file,
            )
            profiles.append(prof)
    return profiles


def compute_upload_photo_requirements(
    custom_config_dir: Path | str | None = None,
    defaults_file: Path | None = None,
) -> UploadPhotoRequirements:
    """Compute unified min/max photo upload requirements across all publishable marketplaces."""
    defaults = load_conservative_defaults(defaults_file=defaults_file)
    profiles = publishable_media_profiles(custom_config_dir, defaults_file)

    if not profiles:
        min_w = int(defaults.get("min_width", 800))
        min_h = int(defaults.get("min_height", 600))
        return UploadPhotoRequirements(
            min_short_side=min(min_w, min_h),
            min_long_side=max(min_w, min_h),
            min_file_bytes=int(defaults.get("min_file_bytes", 1024)),
            max_dimension=int(defaults.get("upload_max_dimension", 8192)),
            max_file_bytes=int(defaults.get("upload_max_file_bytes", 20971520)),
            process_max_dimension=int(defaults.get("process_max_dimension", 1600)),
            marketplaces_checked=[],
        )

    return UploadPhotoRequirements(
        min_short_side=max(min(p.min_width, p.min_height) for p in profiles),
        min_long_side=max(max(p.min_width, p.min_height) for p in profiles),
        min_file_bytes=max(p.min_file_bytes for p in profiles),
        max_dimension=min(p.upload_max_dimension for p in profiles),
        max_file_bytes=min(p.upload_max_file_bytes for p in profiles),
        process_max_dimension=int(defaults.get("process_max_dimension", 1600)),
        marketplaces_checked=[p.marketplace_key for p in profiles],
    )


def compute_effective_photo_bounds(
    custom_config_dir: Path | str | None = None,
    defaults_file: Path | None = None,
) -> EffectivePhotoBounds:
    """Эффективные границы разрешения фото — пересечение всех post-площадок (корр. 4').

    eff_min_w/h — по каждому измерению MAX из минимальных требований площадок
    (фото должно быть не меньше худшего минимума);
    eff_max_w/h — по каждому измерению MIN из максимальных требований площадок.
    """
    profiles = publishable_media_profiles(custom_config_dir, defaults_file)
    defaults = load_conservative_defaults(defaults_file=defaults_file)
    if not profiles:
        return EffectivePhotoBounds(
            eff_min_width=int(defaults.get("min_width", 800)),
            eff_min_height=int(defaults.get("min_height", 600)),
            eff_max_width=int(defaults.get("max_width", 1920)),
            eff_max_height=int(defaults.get("max_height", 1440)),
            marketplaces_checked=[],
        )
    return EffectivePhotoBounds(
        eff_min_width=max(p.min_width for p in profiles),
        eff_min_height=max(p.min_height for p in profiles),
        eff_max_width=min(p.max_width for p in profiles),
        eff_max_height=min(p.max_height for p in profiles),
        marketplaces_checked=[p.marketplace_key for p in profiles],
    )


def photo_violates_marketplace(width: int, height: int, profile: MediaProfile) -> str | None:
    """Причина нарушения индивидуальных границ площадки для фото WxH. None — не нарушает."""
    if width < profile.min_width or height < profile.min_height:
        return (
            f"{width}×{height} px — меньше минимума площадки "
            f"{profile.min_width}×{profile.min_height} px"
        )
    if width > profile.max_width or height > profile.max_height:
        return (
            f"{width}×{height} px — больше максимума площадки "
            f"{profile.max_width}×{profile.max_height} px"
        )
    return None


def validate_uploaded_photo_file(
    file_path: Path | str,
    requirements: UploadPhotoRequirements | None = None,
) -> tuple[int, int]:
    """Validate uploaded photo file against computed marketplace requirements.

    Checks:
    - File readability and byte size bounds (too small / too large).
    - EXIF-transposed dimensions against minimum and maximum bounds.
    - Post-processing aspect ratio safety so scaling down to ``process_max_dimension``
      will not shrink the shorter side below ``min_short_side``.
    """
    path = Path(file_path)
    req = requirements or compute_upload_photo_requirements()

    if not path.is_file():
        raise PhotoUploadValidationError("Файл фотографии не найден.")

    file_bytes = path.stat().st_size
    if file_bytes < req.min_file_bytes:
        raise PhotoUploadValidationError(
            f"Файл фото слишком маленький ({file_bytes} Б). "
            f"Минимальный размер по требованиям площадок: {req.min_file_bytes} Б."
        )
    if file_bytes > req.max_file_bytes:
        mb_actual = file_bytes / (1024 * 1024)
        mb_limit = req.max_file_bytes / (1024 * 1024)
        raise PhotoUploadValidationError(
            f"Файл фото слишком большой ({mb_actual:.1f} МБ). "
            f"Максимально допустимый размер при загрузке: {mb_limit:.1f} МБ."
        )

    try:
        with Image.open(path) as img:
            img.load()
            w, h = img.size
            orientation = img.getexif().get(0x0112)
            if orientation in (5, 6, 7, 8):
                w, h = h, w
    except Exception as exc:
        raise PhotoUploadValidationError(
            "Файл повреждён или не является поддерживаемым изображением (JPEG/PNG)."
        ) from exc

    short_side = min(w, h)
    long_side = max(w, h)

    if short_side < req.min_short_side or long_side < req.min_long_side:
        raise PhotoUploadValidationError(
            f"Фото слишком маленькое ({w}×{h} px). "
            f"Минимальные требования площадок: не менее {req.min_long_side}×{req.min_short_side} px "
            f"(меньшая сторона ≥ {req.min_short_side} px, большая ≥ {req.min_long_side} px)."
        )

    if long_side > req.max_dimension:
        raise PhotoUploadValidationError(
            f"Фото слишком большое ({w}×{h} px). "
            f"Максимально допустимое разрешение при загрузке: {req.max_dimension} px по длинной стороне."
        )

    if long_side > req.process_max_dimension:
        scale = req.process_max_dimension / long_side
        proc_short = int(short_side * scale)
        proc_long = int(long_side * scale)
        if proc_short < req.min_short_side:
            raise PhotoUploadValidationError(
                f"Слишком вытянутое соотношение сторон ({w}×{h} px): после сжатия до {req.process_max_dimension} px "
                f"размер станет {proc_long}×{proc_short} px, что меньше минимума {req.min_long_side}×{req.min_short_side} px для площадок."
            )

    return w, h
