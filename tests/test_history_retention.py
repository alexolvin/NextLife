"""History retention: one month, live stock photos stay, the cutoff instant stays."""

import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from nextlife.core.exceptions import ConfigError
from nextlife.media.models import MediaMaster, MediaOriginal, MediaVariant
from nextlife.services.history_files import PurgeStats, RetentionTargets, purge_artifact_root, purge_backup_root, purge_media_root
from nextlife.services.history_retention import purge_expired_history, retention_cutoff
from nextlife.storage.db import get_db_session
from nextlife.storage.models import BuyCandidate, BuyRequest, Item, ItemPhoto, Job, ResearchResult, ResearchRun

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=40)
CUTOFF = NOW - timedelta(days=30)


def _age(path: Path, moment: datetime) -> None:
    stamp = moment.timestamp()
    os.utime(path, (stamp, stamp), follow_symlinks=False)


def _targets(root: Path) -> RetentionTargets:
    targets = RetentionTargets()
    targets.add_data_dir(root / "data")
    targets.add_project(root)
    backups = root / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    targets.backup_root = backups
    return targets


def _layout(root: Path) -> dict[str, Path]:
    data = root / "data"
    evidence = data / "android" / "evidence"
    loose = root / "evidence"
    media = data / "media"
    for day in ("2026-10-29", "2026-10-30", "2026-11-20"):
        (evidence / day).mkdir(parents=True)
        (evidence / day / "step.txt").write_text(day)
    (loose / "20261029T120000Z").mkdir(parents=True)
    (loose / "20261029T120000Z" / "page.txt").write_text("old")
    (loose / "20261030T120000Z").mkdir(parents=True)
    (loose / "20261030T120000Z" / "page.txt").write_text("edge")
    (loose / "old.txt").write_text("old")
    (loose / "fresh.txt").write_text("fresh")
    (loose / "settings.json").write_text("keep")
    _age(loose / "old.txt", OLD)
    _age(loose / "fresh.txt", NOW)
    _age(loose / "settings.json", OLD)
    outside = root / "outside.jpg"
    outside.write_bytes(b"keep-me")
    link = loose / "linked.jpg"
    link.symlink_to(outside)
    _age(link, OLD)
    (media / "982").mkdir(parents=True)
    (media / "981").mkdir(parents=True)
    (media / "982" / "live.jpg").write_bytes(b"live")
    (media / "981" / "gone.jpg").write_bytes(b"gone")
    (media / "orphan").mkdir()
    (media / "orphan" / "old.jpg").write_bytes(b"old")
    (media / "orphan" / "fresh.jpg").write_bytes(b"fresh")
    (media / "variants").mkdir()
    (media / "variants" / "var_live.jpg").write_bytes(b"live-var")
    (media / "variants" / "var_dead.jpg").write_bytes(b"dead-var")
    for path in (
        media / "982" / "live.jpg",
        media / "981" / "gone.jpg",
        media / "orphan" / "old.jpg",
        media / "variants" / "var_live.jpg",
        media / "variants" / "var_dead.jpg",
    ):
        _age(path, OLD)
    _age(media / "orphan" / "fresh.jpg", NOW)
    exact = loose / "exact.txt"
    exact.write_text("edge")
    _age(exact, CUTOFF)
    backups = root / "backups"
    for name in ("app_pre_20261029_120000", "app_pre_20261030_120000", "notes"):
        directory = backups / name
        directory.mkdir(parents=True)
        (directory / "blob.bin").write_bytes(b"x" * 32)
    return {"outside": outside, "link": link, "media": media, "loose": loose, "evidence": evidence}


def test_unreadable_checkout_is_skipped(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    targets = RetentionTargets()
    try:
        targets.add_project(locked / "NextLife")
    finally:
        locked.chmod(0o755)
    assert targets.media_roots == []
    assert targets.artifact_roots == []


def test_retention_cutoff_rejects_zero_days() -> None:
    with pytest.raises(ConfigError, match="не меньше 1 дня"):
        retention_cutoff(NOW, 0)


def test_files_older_than_a_month_go_and_live_photos_stay(tmp_path: Path) -> None:
    paths = _layout(tmp_path)
    stats = PurgeStats()
    targets = _targets(tmp_path)
    assert targets.backup_root is not None
    purge_media_root(
        targets.media_roots[0],
        cutoff=CUTOFF,
        live_codes={"982"},
        protected_variant_names={"var_live.jpg"},
        dry_run=False,
        stats=stats,
    )
    for artifact in targets.artifact_roots:
        purge_artifact_root(artifact, cutoff=CUTOFF, dry_run=False, stats=stats)
    purge_backup_root(targets.backup_root, cutoff=CUTOFF, dry_run=False, stats=stats)

    assert (paths["media"] / "982" / "live.jpg").is_file()
    assert not (paths["media"] / "981" / "gone.jpg").exists()
    assert not (paths["media"] / "orphan" / "old.jpg").exists()
    assert (paths["media"] / "orphan" / "fresh.jpg").is_file()
    assert (paths["media"] / "variants" / "var_live.jpg").is_file()
    assert not (paths["media"] / "variants" / "var_dead.jpg").exists()
    assert not (paths["evidence"] / "2026-10-29").exists()
    assert (paths["evidence"] / "2026-10-30" / "step.txt").is_file()
    assert (paths["evidence"] / "2026-11-20" / "step.txt").is_file()
    assert not (paths["loose"] / "20261029T120000Z").exists()
    assert (paths["loose"] / "20261030T120000Z" / "page.txt").is_file()
    assert not (paths["loose"] / "old.txt").exists()
    assert (paths["loose"] / "fresh.txt").is_file()
    assert (paths["loose"] / "exact.txt").is_file()
    assert (paths["loose"] / "settings.json").is_file()
    assert not paths["link"].exists()
    assert paths["outside"].read_bytes() == b"keep-me"
    assert not (tmp_path / "backups" / "app_pre_20261029_120000").exists()
    assert (tmp_path / "backups" / "app_pre_20261030_120000" / "blob.bin").is_file()
    assert (tmp_path / "backups" / "notes" / "blob.bin").is_file()
    assert "982" not in stats.media_top


def test_dry_run_does_not_delete(tmp_path: Path) -> None:
    evidence = tmp_path / "evidence"
    (evidence / "2026-10-01").mkdir(parents=True)
    (evidence / "2026-10-01" / "shot.txt").write_text("old")
    stats = PurgeStats()
    purge_artifact_root(evidence, cutoff=CUTOFF, dry_run=True, stats=stats)
    assert (evidence / "2026-10-01" / "shot.txt").is_file()
    assert stats.files_removed == 1


def test_database_rows_follow_the_same_month(tmp_path: Path) -> None:
    media = tmp_path / "data" / "media"
    (media / "981").mkdir(parents=True)
    (media / "982").mkdir(parents=True)
    gone = media / "981" / "gone.jpg"
    live = media / "982" / "live.jpg"
    gone.write_bytes(b"gone")
    live.write_bytes(b"live")
    _age(gone, OLD)
    _age(live, OLD)
    targets = RetentionTargets()
    targets.add_data_dir(tmp_path / "data")
    old_request = str(uuid.uuid4())
    fresh_request = str(uuid.uuid4())
    old_run = str(uuid.uuid4())
    fresh_run = str(uuid.uuid4())
    old_job = str(uuid.uuid4())
    fresh_job = str(uuid.uuid4())

    with get_db_session() as session:
        session.add(Item(
            code="981", kind="SELL", title="снято", category_key="other", attrs={},
            condition_key="used", defects={}, status="DELETED",
        ))
        session.add(Item(
            code="982", kind="SELL", title="на полке", category_key="other", attrs={},
            condition_key="used", defects={}, status="ACTIVE",
        ))
        session.flush()
        session.add(MediaOriginal(
            item_code="981", file_path=str(gone), sha256="a" * 64, file_bytes=4, exif_data={}, created_at=OLD,
        ))
        kept_original = MediaOriginal(
            item_code="982", file_path=str(live), sha256="b" * 64, file_bytes=4, exif_data={}, created_at=OLD,
        )
        session.add(kept_original)
        session.flush()
        master = MediaMaster(
            original_id=kept_original.id, file_path=str(live), sha256="c" * 64, width=1, height=1, created_at=OLD,
        )
        session.add(master)
        session.flush()
        session.add(MediaVariant(
            master_id=master.id, marketplace_key="bazos_cz", role="GALLERY", profile_hash="h" * 64,
            file_path=str(media / "variants" / "var_live.jpg"), sha256="d" * 64, width=1, height=1,
            file_bytes=4, created_at=OLD,
        ))
        session.add(ItemPhoto(
            item_code="981", role="ORIGINAL", path=str(gone), sha256="e" * 64, width=1, height=1, created_at=OLD,
        ))
        session.add(BuyRequest(
            id=old_request, query="old", attrs={}, currency="CZK", status="COMPLETED", created_at=OLD,
        ))
        session.add(BuyRequest(
            id=fresh_request, query="fresh", attrs={}, currency="CZK", status="COMPLETED", created_at=NOW,
        ))
        session.flush()
        session.add(BuyCandidate(
            request_id=old_request, marketplace_key="bazos_cz", external_url="https://example.cz/old",
            price=Decimal("10"), currency="CZK", price_base=Decimal("10"), created_at=OLD,
        ))
        session.add(BuyCandidate(
            request_id=fresh_request, marketplace_key="bazos_cz", external_url="https://example.cz/fresh",
            price=Decimal("10"), currency="CZK", price_base=Decimal("10"), created_at=NOW,
        ))
        session.add(ResearchRun(
            id=old_run, item_code="981", status="FINISHED", marketplaces={}, error={}, created_at=OLD,
        ))
        session.add(ResearchRun(
            id=fresh_run, item_code="982", status="FINISHED", marketplaces={}, error={}, created_at=NOW,
        ))
        session.flush()
        session.add(ResearchResult(
            run_id=old_run, marketplace_key="bazos_cz", external_url="https://example.cz/r",
            title="old", price=Decimal("10"), currency="CZK", price_base=Decimal("10"),
            fx_rate_date=OLD.date(), raw={}, created_at=OLD,
        ))
        session.add(Job(
            id=old_job, kind="PUBLISH_LISTING", payload={}, state="DONE",
            idempotency_key=f"history-old-{old_job}", run_after=OLD, created_at=OLD,
        ))
        session.add(Job(
            id=fresh_job, kind="PUBLISH_LISTING", payload={}, state="PENDING",
            idempotency_key=f"history-fresh-{fresh_job}", run_after=NOW, created_at=OLD,
        ))
        session.flush()

        result = purge_expired_history(session, now=NOW, retention_days=30, targets=targets, dry_run=False)

        assert not gone.exists()
        assert live.is_file()
        assert session.get(BuyRequest, old_request) is None
        assert session.get(BuyRequest, fresh_request) is not None
        assert session.get(ResearchRun, old_run) is None
        assert session.get(ResearchRun, fresh_run) is not None
        assert session.get(Job, old_job) is None
        assert session.get(Job, fresh_job) is not None
        assert session.query(MediaOriginal).filter_by(item_code="981").count() == 0
        assert session.query(MediaOriginal).filter_by(item_code="982").count() == 1
        assert session.query(ItemPhoto).filter_by(item_code="981").count() == 0
        assert result["buy_requests_removed"] >= 1
        assert result["research_runs_removed"] >= 1
        assert result["jobs_removed"] >= 1
        assert "982" in result["live_codes"]
        assert "981" not in result["live_codes"]

        session.query(MediaVariant).filter(MediaVariant.master_id == master.id).delete(synchronize_session=False)
        session.query(MediaMaster).filter(MediaMaster.id == master.id).delete(synchronize_session=False)
        session.query(MediaOriginal).filter(MediaOriginal.item_code.in_(["981", "982"])).delete(synchronize_session=False)
        session.query(ItemPhoto).filter(ItemPhoto.item_code.in_(["981", "982"])).delete(synchronize_session=False)
        session.query(ResearchResult).filter(ResearchResult.run_id.in_([old_run, fresh_run])).delete(synchronize_session=False)
        session.query(ResearchRun).filter(ResearchRun.id.in_([old_run, fresh_run])).delete(synchronize_session=False)
        session.query(BuyCandidate).filter(BuyCandidate.request_id.in_([old_request, fresh_request])).delete(synchronize_session=False)
        session.query(BuyRequest).filter(BuyRequest.id.in_([old_request, fresh_request])).delete(synchronize_session=False)
        session.query(Job).filter(Job.id.in_([old_job, fresh_job])).delete(synchronize_session=False)
        session.query(Item).filter(Item.code.in_(["981", "982"])).delete(synchronize_session=False)
