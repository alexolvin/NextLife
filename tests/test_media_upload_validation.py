"""Tests for upload-time photo dimension and size validation across marketplace profiles."""

from __future__ import annotations

import io
import os
from pathlib import Path

from PIL import Image
import pytest
from fastapi.testclient import TestClient

from nextlife.api.main import create_app
from nextlife.core.secrets import resolve_secret
from nextlife.media.profiles import (
    PhotoUploadValidationError,
    UploadPhotoRequirements,
    compute_upload_photo_requirements,
    validate_uploaded_photo_file,
)
from nextlife.services.lot_creation import create_item_and_lot
from nextlife.storage.db import get_db_session
from nextlife.storage.models import ItemPhoto
from tests.conftest import clean_database


def _jpeg_bytes(width: int, height: int, color: str = "navy") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="JPEG")
    return buf.getvalue()


def test_compute_upload_requirements_from_marketplace_configs(tmp_path: Path) -> None:
    """Computed upload envelope aggregates strictest limits across all publishable marketplaces."""
    req = compute_upload_photo_requirements()
    assert req.min_short_side == 600
    assert req.min_long_side == 800
    assert req.min_file_bytes >= 1024
    assert req.max_dimension >= 4000
    assert req.max_file_bytes >= 5 * 1024 * 1024
    assert "annonce_cz" in req.marketplaces_checked
    assert "zbozi_cz" not in req.marketplaces_checked

    # Custom config directory with stricter marketplace raises the minimum dynamically
    (tmp_path / "strict_mp.yaml").write_text(
        """
key: strict_mp
enabled: true
capabilities:
  post: true
  max_photos: 5
media:
  min_width: 1024
  min_height: 768
  min_file_bytes: 2048
  upload_max_dimension: 4096
  upload_max_file_bytes: 10485760
  verified_at: "2026-12-05"
""",
        encoding="utf-8",
    )
    (tmp_path / "search_only.yaml").write_text(
        """
key: search_only
enabled: true
capabilities:
  post: false
  max_photos: 0
media:
  min_width: 3000
  min_height: 3000
  verified_at: "2026-12-05"
""",
        encoding="utf-8",
    )
    custom_req = compute_upload_photo_requirements(custom_config_dir=tmp_path)
    assert custom_req.min_long_side == 1024
    assert custom_req.min_short_side == 768
    assert custom_req.min_file_bytes == 2048
    assert custom_req.max_dimension == 4096
    assert custom_req.max_file_bytes == 10485760
    assert custom_req.marketplaces_checked == ["strict_mp"]


def test_validate_uploaded_photo_file_rejects_too_small_and_too_large(tmp_path: Path) -> None:
    """Rejects 800x392 (Annonce ERROR_DIMENSION), 640x480, stretched 2400x600, oversized, corrupt."""
    req = compute_upload_photo_requirements()

    # 1. Exact Annonce.cz failure dimension: 800x392
    p_800x392 = tmp_path / "narrow.jpg"
    p_800x392.write_bytes(_jpeg_bytes(800, 392))
    with pytest.raises(PhotoUploadValidationError, match="слишком маленькое"):
        validate_uploaded_photo_file(p_800x392, req)

    # 2. 640x480
    p_640 = tmp_path / "vga.jpg"
    p_640.write_bytes(_jpeg_bytes(640, 480))
    with pytest.raises(PhotoUploadValidationError, match="слишком маленькое"):
        validate_uploaded_photo_file(p_640, req)

    # 3. Extreme aspect ratio 2400x600 -> shrinks to 1600x400 (< 600 short side)
    p_pano = tmp_path / "pano.jpg"
    p_pano.write_bytes(_jpeg_bytes(2400, 600))
    with pytest.raises(PhotoUploadValidationError, match="соотношение сторон"):
        validate_uploaded_photo_file(p_pano, req)

    # 4. Too large resolution (> max_dimension)
    strict_max = req.model_copy(update={"max_dimension": 2000})
    p_big_res = tmp_path / "huge_res.jpg"
    p_big_res.write_bytes(_jpeg_bytes(2400, 1800))
    with pytest.raises(PhotoUploadValidationError, match="слишком большое"):
        validate_uploaded_photo_file(p_big_res, strict_max)

    # 5. File size over limit
    strict_bytes = req.model_copy(update={"max_file_bytes": 5000})
    p_big_bytes = tmp_path / "huge_bytes.jpg"
    p_big_bytes.write_bytes(_jpeg_bytes(1600, 1200))
    with pytest.raises(PhotoUploadValidationError, match="слишком большой"):
        validate_uploaded_photo_file(p_big_bytes, strict_bytes)

    # 6. File too small (< 1024 bytes)
    p_tiny_bytes = tmp_path / "tiny.jpg"
    p_tiny_bytes.write_bytes(b"123")
    with pytest.raises(PhotoUploadValidationError, match="слишком маленький"):
        validate_uploaded_photo_file(p_tiny_bytes, req)

    # 7. Corrupt file
    p_bad = tmp_path / "corrupt.jpg"
    p_bad.write_bytes(b"not an image" * 200)
    with pytest.raises(PhotoUploadValidationError, match="повреждён"):
        validate_uploaded_photo_file(p_bad, req)

    # 8. Valid landscape (800x600), portrait (600x800), and phone shot (4032x3024) pass
    for name, w, h in [("land.jpg", 800, 600), ("port.jpg", 600, 800), ("phone.jpg", 4032, 3024)]:
        p_ok = tmp_path / name
        p_ok.write_bytes(_jpeg_bytes(w, h))
        assert validate_uploaded_photo_file(p_ok, req) == (w, h)


def test_api_and_ui_upload_reject_invalid_photo_before_ingest() -> None:
    """Uploading 800x392 via API returns 422, via UI redirects with ?err=, and stores nothing in DB."""
    app = create_app()
    client = TestClient(app)
    token = resolve_secret("NEXTLIFE_WEB_TOKEN")
    headers = {"Authorization": f"Bearer {token}", "Cookie": f"nextlife_token={token}"}
    oc_token = os.environ.get("NEXTLIFE_OPENCLAW_TOKEN", "")

    with get_db_session() as session:
        clean_database(session)
        created = create_item_and_lot(session, title="Upload Guard Test", category_key="pc")
        code = created["item_code"]
        session.commit()

    bad_jpg = _jpeg_bytes(800, 392)
    r_api = client.post(
        f"/api/items/{code}/photos",
        files={"files": ("bad_800x392.jpg", bad_jpg, "image/jpeg")},
        headers=headers,
    )
    assert r_api.status_code == 422
    assert "800×392" in r_api.json()["detail"]

    r_ui = client.post(
        f"/ui/items/{code}/photos/upload",
        files={"files": ("bad_800x392.jpg", bad_jpg, "image/jpeg")},
        headers=headers,
        follow_redirects=False,
    )
    assert r_ui.status_code == 303
    assert "err=" in r_ui.headers["location"]

    if oc_token:
        r_oc = client.post(
            f"/api/oc/items/{code}/photos",
            files={"files": ("bad_800x392.jpg", bad_jpg, "image/jpeg")},
            headers={"Authorization": f"Bearer {oc_token}"},
        )
        assert r_oc.status_code == 422

    with get_db_session() as session:
        count = session.query(ItemPhoto).filter(ItemPhoto.item_code == code).count()
        assert count == 0

    # Valid photo succeeds cleanly
    ok_jpg = _jpeg_bytes(1200, 900)
    r_ok = client.post(
        f"/api/items/{code}/photos",
        files={"files": ("good_1200x900.jpg", ok_jpg, "image/jpeg")},
        headers=headers,
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["uploaded_count"] == 1
