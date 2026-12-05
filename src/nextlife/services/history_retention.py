"""Delete historical junk older than one month.

Photos of items that are still on the shelf stay, even if the file is old.
Search logs, price-research runs, finished jobs, publish and search evidence,
and files that nothing references are removed once they are strictly older than
``history_retention_days`` (default 30). A record from exactly that moment stays.

The worker calls :func:`purge_expired_history` once a day. The same entry point
is ``python -m nextlife.services.history_retention``.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from nextlife.core.config import load_config
from nextlife.core.exceptions import ConfigError
from nextlife.media.models import MediaMaster, MediaOriginal, MediaVariant
from nextlife.services.history_files import (
    PurgeStats,
    RetentionTargets,
    default_targets,
    locate_stored_file,
    purge_artifact_root,
    purge_backup_root,
    purge_media_root,
)
from nextlife.storage.models import (
    BuyCandidate,
    BuyRequest,
    Item,
    ItemPhoto,
    Job,
    ResearchResult,
    ResearchRun,
)

_TERMINAL_JOB_STATES = ("DONE", "FAILED", "CANCELLED")


def retention_cutoff(now: datetime | None, retention_days: int) -> datetime:
    """Instant strictly before which history is expired. That instant itself stays."""
    if retention_days < 1:
        raise ConfigError(
            "Срок хранения истории должен быть не меньше 1 дня. "
            "Проверьте history_retention_days в config/nextlife.yaml."
        )
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment - timedelta(days=retention_days)


def _days(retention_days: int | None) -> int:
    if retention_days is None:
        retention_days = load_config().app.history_retention_days
    return retention_days


def _live_codes(session: Session) -> set[str]:
    return set(session.scalars(select(Item.code).where(Item.status != "DELETED")).all())


def _protected_variant_names(session: Session, live_codes: set[str], cutoff: datetime) -> set[str]:
    """Basenames of variants that belong to a live item or are still inside the window."""
    conditions = [MediaVariant.created_at >= cutoff]
    if live_codes:
        conditions.append(MediaOriginal.item_code.in_(live_codes))
    rows = session.scalars(
        select(MediaVariant.file_path)
        .join(MediaMaster, MediaVariant.master_id == MediaMaster.id)
        .join(MediaOriginal, MediaMaster.original_id == MediaOriginal.id)
        .where(or_(*conditions))
    ).all()
    return {Path(path).name for path in rows if path}


def _path_bases(targets: RetentionTargets) -> list[Path]:
    bases = [Path.cwd()]
    for media in targets.media_roots:
        bases.append(media.parent)
        if media.parent.name == "data":
            bases.append(media.parent.parent)
    return bases


def _drop_stored_files(
    paths: list[str],
    *,
    targets: RetentionTargets,
    live_codes: set[str],
    protected_names: set[str],
    dry_run: bool,
    stats: PurgeStats,
) -> None:
    bases = _path_bases(targets)
    for raw in paths:
        located = locate_stored_file(raw, bases, targets.media_roots)
        if located is None:
            continue
        path, media, top = located
        if top in live_codes:
            continue
        if top == "variants" and path.name in protected_names:
            continue
        stats.take(path, media, dry_run=dry_run, top=top or path.name)


def _purge_media_rows(
    session: Session,
    *,
    cutoff: datetime,
    live_codes: set[str],
    targets: RetentionTargets,
    protected_names: set[str],
    dry_run: bool,
    stats: PurgeStats,
) -> int:
    original_stmt = select(MediaOriginal).where(MediaOriginal.created_at < cutoff)
    photo_stmt = select(ItemPhoto).where(ItemPhoto.created_at < cutoff)
    if live_codes:
        original_stmt = original_stmt.where(MediaOriginal.item_code.notin_(live_codes))
        photo_stmt = photo_stmt.where(ItemPhoto.item_code.notin_(live_codes))
    originals = list(session.scalars(original_stmt).all())
    photos = list(session.scalars(photo_stmt).all())
    original_ids = [row.id for row in originals]
    masters: list[MediaMaster] = []
    variants: list[MediaVariant] = []
    if original_ids:
        masters = list(session.scalars(select(MediaMaster).where(MediaMaster.original_id.in_(original_ids))).all())
        master_ids = [row.id for row in masters]
        if master_ids:
            variants = list(
                session.scalars(select(MediaVariant).where(MediaVariant.master_id.in_(master_ids))).all()
            )
    stored = [row.file_path for row in (*originals, *masters, *variants)]
    stored.extend(row.path for row in photos)
    _drop_stored_files(
        stored,
        targets=targets,
        live_codes=live_codes,
        protected_names=protected_names,
        dry_run=dry_run,
        stats=stats,
    )
    removed = len(originals) + len(masters) + len(variants) + len(photos)
    if dry_run or removed == 0:
        return removed
    photo_ids = [row.id for row in photos]
    if photo_ids:
        session.execute(
            update(ItemPhoto).where(ItemPhoto.derived_from_id.in_(photo_ids)).values(derived_from_id=None)
        )
        session.execute(delete(ItemPhoto).where(ItemPhoto.id.in_(photo_ids)))
    if original_ids:
        # Masters and variants leave with the original via ON DELETE CASCADE.
        session.execute(delete(MediaOriginal).where(MediaOriginal.id.in_(original_ids)))
    session.flush()
    return removed


def _purge_log_rows(session: Session, *, cutoff: datetime, dry_run: bool) -> dict[str, int]:
    request_ids = list(session.scalars(select(BuyRequest.id).where(BuyRequest.created_at < cutoff)).all())
    run_ids = list(session.scalars(select(ResearchRun.id).where(ResearchRun.created_at < cutoff)).all())
    job_ids = list(
        session.scalars(
            select(Job.id).where(Job.state.in_(_TERMINAL_JOB_STATES), Job.created_at < cutoff)
        ).all()
    )
    candidate_count = 0
    if request_ids:
        candidate_count = len(
            session.scalars(select(BuyCandidate.id).where(BuyCandidate.request_id.in_(request_ids))).all()
        )
    result_count = 0
    if run_ids:
        result_count = len(
            session.scalars(select(ResearchResult.id).where(ResearchResult.run_id.in_(run_ids))).all()
        )
    if not dry_run:
        if request_ids:
            session.execute(delete(BuyCandidate).where(BuyCandidate.request_id.in_(request_ids)))
            session.execute(delete(BuyRequest).where(BuyRequest.id.in_(request_ids)))
        if run_ids:
            session.execute(delete(ResearchResult).where(ResearchResult.run_id.in_(run_ids)))
            session.execute(delete(ResearchRun).where(ResearchRun.id.in_(run_ids)))
        if job_ids:
            session.execute(delete(Job).where(Job.id.in_(job_ids)))
        session.flush()
    return {
        "buy_requests_removed": len(request_ids),
        "buy_candidates_removed": candidate_count,
        "research_runs_removed": len(run_ids),
        "research_results_removed": result_count,
        "jobs_removed": len(job_ids),
    }


def purge_expired_history(
    session: Session,
    *,
    now: datetime | None = None,
    retention_days: int | None = None,
    targets: RetentionTargets | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Remove historical files and log rows older than the retention window.

    Live stock photos (any item status other than DELETED) are kept regardless
    of age. Comparison is strict: data from exactly ``retention_days`` ago stays.
    """
    days = _days(retention_days)
    cutoff = retention_cutoff(now, days)
    chosen = targets if targets is not None else default_targets()
    live_codes = _live_codes(session)
    protected_names = _protected_variant_names(session, live_codes, cutoff)
    stats = PurgeStats()
    rows = _purge_log_rows(session, cutoff=cutoff, dry_run=dry_run)
    media_rows = _purge_media_rows(
        session,
        cutoff=cutoff,
        live_codes=live_codes,
        targets=chosen,
        protected_names=protected_names,
        dry_run=dry_run,
        stats=stats,
    )
    for media in chosen.media_roots:
        purge_media_root(
            media,
            cutoff=cutoff,
            live_codes=live_codes,
            protected_variant_names=protected_names,
            dry_run=dry_run,
            stats=stats,
        )
    for artifact in chosen.artifact_roots:
        purge_artifact_root(artifact, cutoff=cutoff, dry_run=dry_run, stats=stats)
    for log_file in chosen.log_files:
        modified = datetime.fromtimestamp(log_file.stat().st_mtime, UTC)
        if modified < cutoff:
            stats.take(log_file, log_file.parent, dry_run=dry_run)
    if chosen.backup_root is not None:
        purge_backup_root(chosen.backup_root, cutoff=cutoff, dry_run=dry_run, stats=stats)
    return {
        "retention_days": days,
        "cutoff": cutoff.isoformat(),
        "dry_run": dry_run,
        "live_codes": sorted(live_codes),
        "files_removed": stats.files_removed,
        "dirs_removed": stats.dirs_removed,
        "bytes_removed": stats.bytes_removed,
        "skipped": stats.skipped,
        "media_rows_removed": media_rows,
        "roots": stats.roots,
        "media_top": stats.media_top,
        **rows,
    }


def format_report(result: dict[str, Any]) -> str:
    """Russian summary of one retention pass."""
    megabytes = result["bytes_removed"] / (1024 * 1024)
    verb = "Можно удалить" if result["dry_run"] else "Удалено"
    kept = ", ".join(result["live_codes"]) or "таких позиций нет"
    lines = [
        f"{verb}: файлов {result['files_removed']} ({megabytes:.1f} МБ), каталогов {result['dirs_removed']}.",
        (
            f"Журналы поиска: запросов {result['buy_requests_removed']}, "
            f"кандидатов {result['buy_candidates_removed']}."
        ),
        (
            f"Оценки цены: прогонов {result['research_runs_removed']}, "
            f"строк {result['research_results_removed']}."
        ),
        f"Фото снятых с полки позиций: записей {result['media_rows_removed']}.",
        f"Завершённые задачи: {result['jobs_removed']}.",
        (
            f"Срок хранения {result['retention_days']} дней. "
            f"Старше {result['cutoff']} удаляется, этот момент остаётся."
        ),
        f"Фото позиций на складе не удаляются: {kept}.",
    ]
    if result["skipped"]:
        lines.append(
            f"Не удалось удалить {result['skipped']} объектов из-за прав доступа. "
            "Повторите очистку от пользователя nextlife."
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Удалить фото, логи поиска и размещения старше месяца.")
    parser.add_argument("--dry-run", action="store_true", help="Посчитать, ничего не удалять")
    parser.add_argument("--days", type=int, default=None, help="Глубина хранения в днях")
    args = parser.parse_args(argv)
    from nextlife.storage.db import get_db_session

    try:
        with get_db_session() as session:
            result = purge_expired_history(session, retention_days=args.days, dry_run=args.dry_run)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(format_report(result))
    for root, info in sorted(result["roots"].items()):
        if not info["files"] and not info["dirs"]:
            continue
        megabytes = info["bytes"] / (1024 * 1024)
        print(f"  {root}: файлов {info['files']} ({megabytes:.1f} МБ), каталогов {info['dirs']}")
    overlap = sorted(set(result["media_top"]) & set(result["live_codes"]))
    if overlap:
        print(
            "ОШИБКА: очистка затронула фото живых позиций: " + ", ".join(overlap),
            file=sys.stderr,
        )
        return 1
    if result["media_top"]:
        preview = ", ".join(f"{name}={count}" for name, count in sorted(result["media_top"].items())[:40])
        print(f"Каталоги фото (первые 40): {preview}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
