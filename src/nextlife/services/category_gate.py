"""Category filter (TZ Connectors 5.7).

A lot outside ``allowed_categories`` is not queued. The reason is shown
in the stock UI and returned as NOT_ALLOWED by the operational publish.
"""

from __future__ import annotations

from typing import Any


def category_rejection(mp_cfg: Any, category_key: str | None) -> str | None:
    allowed = getattr(mp_cfg, "allowed_categories", None)
    if not allowed:
        return None
    if category_key and category_key in allowed:
        return None
    title = getattr(mp_cfg, "title", None) or getattr(mp_cfg, "key", "")
    reason = getattr(mp_cfg, "filter_reason", None) or (
        f"Категория {category_key or '—'} не входит в разрешённые для {title}: {', '.join(allowed)}."
    )
    evidence = getattr(mp_cfg, "rules_evidence", None)
    if evidence:
        return f"{reason} Доказательство: {evidence}"
    return reason


def _capabilities(mp: Any) -> dict[str, Any]:
    caps = getattr(mp, "capabilities", None)
    return caps if isinstance(caps, dict) else {}


def publish_blocked_message(key: str, title: str, caps: dict[str, Any] | None = None) -> tuple[str, str]:
    """Why an offer must not be sent, and the next step. No procedure for a blocked shop."""
    caps = caps or {}
    name = title or key
    if caps.get("new_offers") or key == "zbozi_cz":
        return (
            f"{name} только ищет цены и варианты новых товаров. Публикация объявления выключена.",
            "Это площадка для покупки, не для продажи. Объявление не отправлялось.",
        )
    if key == "kleinanzeigen_de":
        return (
            "Kleinanzeigen.de принимает SMS на номера ЕС, ЕЭЗ и Швейцарии, чешский мобильный номер к ним относится. "
            "Сценария публикации нет, поэтому объявление не отправлено.",
            "Приложение на телефоне есть. Форма продажи не заполняется, пока сценарий не написан.",
        )
    if key == "olx_pl":
        return (
            "OLX.pl — отдельный польский сервис. Чешский аккаунт туда не переносится. "
            "Первое объявление требует подтверждённый телефон, а выплата за посылку — польский счёт и PESEL. "
            "Публикация из Чехии не включена. Объявление не отправлено.",
            "Не включайте OLX.pl без польского счёта и польского аккаунта.",
        )
    if key == "willhaben_at":
        return (
            "Willhaben.at требует подтверждение телефона. В справке не сказано, что чешский номер принимается. "
            "Публикация не включена. Объявление не отправлено.",
            "Статья «Wie funktioniert die Telefonverifizierung?» на hilfe.willhaben.at не перечисляет страны.",
        )
    return (
        f"Площадка {name} не поддерживает автоматическую публикацию. Объявление не отправлено.",
        "Текст можно скопировать и разместить вручную.",
    )


def eligible_publish_keys(config: Any, category_key: str | None, keys: list[str]) -> list[str]:
    """Drop category-rejected, search-only and new-offer shops. Keep the preferred order."""
    priority = [
        "bazos_cz",
        "sbazar_cz",
        "aukro_cz",
        "bazar_cz",
        "mimibazar_cz",
        "vinted",
        "ebay",
        "facebook_marketplace",
        "bazos_sk",
        "hyperinzerce_cz",
        "annonce_cz",
        "willhaben_at",
        "olx_pl",
        "kleinanzeigen_de",
        "trhknih_cz",
    ]
    kept = []
    for key in keys:
        mp = config.marketplaces.get(key)
        if mp is None or category_rejection(mp, category_key):
            continue
        caps = _capabilities(mp)
        if caps.get("new_offers"):
            continue
        if caps and not caps.get("post") and not caps.get("publish"):
            continue
        kept.append(key)
    kept.sort(key=lambda name: priority.index(name) if name in priority else 99)
    return kept


def rejections_for_item(config: Any, category_key: str | None) -> list[dict[str, str]]:
    rows = []
    for key, mp in config.marketplaces.items():
        reason = category_rejection(mp, category_key)
        if reason:
            rows.append({"marketplace": key, "title": getattr(mp, "title", key), "reason": reason})
    return rows
