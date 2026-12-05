"""SBazar.cz publish through the official Android app (PhoneBroker)."""

from __future__ import annotations

import logging
import re
import time
import xml.etree.ElementTree as ElementTree
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nextlife.android.errors import AndroidBridgeError, BrokerMaintenanceError
from nextlife.android.transport import make_phone_broker_transport
from nextlife.core.config import load_config

log = logging.getLogger("nextlife.sbazar_android")

Box = tuple[int, int, int, int]


def _bounds(b_str: str) -> Box | None:
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", (b_str or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))


def _center(box: Box) -> tuple[int, int]:
    return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2


def _nodes(xml: str) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return nodes
    for node in root.iter("node"):
        b = _bounds(node.get("bounds", ""))
        nodes.append(
            {
                "cls": (node.get("class") or "").split(".")[-1],
                "text": (node.get("text") or "").strip(),
                "desc": (node.get("content-desc") or "").strip(),
                "resource_id": (node.get("resource-id") or "").strip(),
                "bounds": b,
                "click": node.get("clickable") == "true",
            }
        )
    return nodes


def _visible_texts(xml: str) -> list[str]:
    seen: list[str] = []
    for node in _nodes(xml):
        for raw in (node["text"], node["desc"]):
            item = (raw or "").strip()
            if item and item not in seen:
                seen.append(item)
    return seen


def _read_ui(transport: Any) -> str:
    res = transport._op("ui_dump")
    return res.get("xml", "")


def _tap_box(transport: Any, box: Box) -> None:
    x, y = _center(box)
    transport._op("tap", {"x": x, "y": y})


def _key_back(transport: Any) -> None:
    transport._op("keyevent", {"keycode": 4})


def _photo_files(photo_paths: list[str] | None, item_code: str) -> list[Path]:
    files = [Path(p) for p in (photo_paths or []) if p]
    if not files and item_code:
        from nextlife.media.pipeline import display_photo_for_chain, logical_photo_chains
        from nextlife.storage.db import get_db_session

        with get_db_session() as session:
            chains = logical_photo_chains(session, item_code)[:8]
            files = []
            for ch in chains:
                p = display_photo_for_chain(ch)
                if p.path and Path(p.path).is_file():
                    files.append(Path(p.path))
    return files[:8]


def _blob(node: dict[str, Any]) -> str:
    return f"{node.get('text') or ''} {node.get('desc') or ''}".lower()


def _screen_line(xml: str) -> str:
    shown: list[str] = []
    for item in _visible_texts(xml):
        item = re.sub(r"\+?\d[\d\s]{7,}", "<tel>", item)
        if item and item not in shown:
            shown.append(item)
    return ", ".join(shown[:12]) or "пусто"


def _tap_words(transport: Any, xml: str, words: tuple[str, ...]) -> bool:
    hits = [node for node in _nodes(xml) if node.get("bounds") and any(word in _blob(node) for word in words)]
    pool = [node for node in hits if node.get("click")] or hits
    if not pool:
        return False
    chosen = max(pool, key=lambda node: node["bounds"][1])
    _tap_box(transport, chosen["bounds"])
    return True


def _open_create(transport: Any, steps: list[str], errors: list[str]) -> str | None:
    xml = _read_ui(transport)
    if not any(w in _screen_line(xml).lower() for w in ("přidat", "pridat", "vytvořit", "vytvorit")):
        transport._op("launch")
        time.sleep(2.2)
        xml = _read_ui(transport)
    rows = [node for node in _nodes(xml) if node.get("bounds")]
    height = max((node["bounds"][3] for node in rows), default=2400)
    width = max((node["bounds"][2] for node in rows), default=1080)
    words = ("přidat", "pridat", "vytvořit", "vytvorit")
    cands = [
        node for node in rows
        if node.get("click") and node["bounds"][1] >= height * 0.8 and any(word in _blob(node) for word in words)
    ]
    if not cands:
        errors.append(
            "На нижней панели SBazar нет центральной кнопки «Přidat». "
            f"На экране: {_screen_line(xml)}. Объявление не отправлено. "
            "Устранение: откройте главный экран SBazar и повторите."
        )
        return None
    chosen = min(cands, key=lambda node: abs((node["bounds"][0] + node["bounds"][2]) / 2 - width / 2))
    _tap_box(transport, chosen["bounds"])
    steps.append("tapped center Přidat")
    time.sleep(2.2)
    xml = _read_ui(transport)
    screen = _screen_line(xml).lower()
    if "co prodáváte" not in screen and "vytvořit nabídku" not in screen:
        errors.append(
            "Форма SBazar не открылась после «Přidat». "
            f"На экране: {_screen_line(xml)}. Объявление не отправлено."
        )
        return None
    steps.append("create offer screen open")
    return xml


def _settle(transport: Any, steps: list[str]) -> None:
    """Leave Recents, a leftover camera, or a discard dialog before a new offer."""
    for _ in range(4):
        xml = _read_ui(transport)
        low = _screen_line(xml).lower()
        if "recents" in low or "clear all" in low:
            if not _tap_words(transport, xml, ("sbazar",)):
                return
            steps.append("resumed SBazar from recents")
            time.sleep(1.2)
            continue
        if "z galerie" in low or "titulní fotka" in low or "titulni fotka" in low:
            _key_back(transport)
            steps.append("left leftover camera")
            time.sleep(0.8)
            continue
        if "zahodit" in low or "neukládat" in low or "neukladat" in low:
            _tap_words(transport, xml, ("zahodit", "neukládat", "neukladat"))
            steps.append("discarded leftover draft")
            time.sleep(0.6)
            continue
        if "všechny kategorie" in low or "vsechny kategorie" in low or "hledat kategorii" in low:
            if not _tap_words(transport, xml, ("zpět", "zpet")):
                _key_back(transport)
            steps.append("left leftover category picker")
            time.sleep(0.8)
            continue
        if "vytvořit nabídku" in low or "co prodáváte" in low:
            _tap_words(transport, xml, ("zavřít", "zavrit"))
            steps.append("closed leftover form")
            time.sleep(0.7)
            continue
        return


def _drop_draft(transport: Any, xml: str, steps: list[str]) -> None:
    low = _screen_line(xml).lower()
    if "titulní" not in low and "titulni" not in low and "zahodit" not in low:
        return
    steps.append("discarded leftover draft")
    _tap_words(transport, xml, ("zavřít", "zavrit"))
    time.sleep(0.7)
    _tap_words(transport, _read_ui(transport), ("zahodit", "neukládat", "neukladat"))
    time.sleep(0.5)
    _key_back(transport)
    time.sleep(0.8)


def sbazar_android_publish_listing(
    *,
    title: str,
    description: str,
    price: str,
    category: str = "Grafické karty",
    location: str = "Praha",
    seller_phone: str = "",
    dry_run: bool = False,
    item_code: str = "",
    photo_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Publish an ad on SBazar.cz via the official Android application."""
    steps: list[str] = []
    errors: list[str] = []

    from nextlife.services.sbazar_form import _parse_price_czk

    clean_price = _parse_price_czk(price)
    if not title.strip() or not description.strip() or not clean_price:
        return {
            "ok": False,
            "steps": steps,
            "errors": ["Не заполнены заголовок, описание или цена."],
            "evidence_path": "",
            "final_url": "",
            "dry_run": dry_run,
            "channel": "android",
            "item_code": item_code,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    files = _photo_files(photo_paths, item_code)
    cfg = load_config().app.android_bridge.phone_broker
    transport = make_phone_broker_transport(cfg)
    transport.lease_max_duration_s = 600
    evidence = ""
    final_url = ""

    try:
        transport.begin("sbazar_cz", "interactive")
        transport.open_app()
        time.sleep(2.5)
        _settle(transport, steps)

        # 1. Push photos if available
        if files:
            transport.push_media(files)
            steps.append(f"photos pushed: {len(files)}")
            time.sleep(1.0)

        xml = _open_create(transport, steps, errors)
        if xml is None:
            return _make_result(False, steps, errors, evidence, dry_run, item_code, final_url)
        _drop_draft(transport, xml, steps)
        if steps and steps[-1] == "discarded leftover draft":
            xml = _open_create(transport, steps, errors)
            if xml is None:
                return _make_result(False, steps, errors, evidence, dry_run, item_code, final_url)

        if not files:
            errors.append(
                "У объявления нет фотографий. Объявление не отправлено. Устранение: добавьте снимки лота."
            )
            _key_back(transport)
            return _make_result(False, steps, errors, evidence, dry_run, item_code, final_url)
        if dry_run:
            steps.append("dry run; offer not submitted")
            _key_back(transport)
            return _make_result(not errors, steps, errors, evidence, dry_run, item_code, final_url)

        from nextlife.services.sbazar_form import complete_sbazar_form

        final_url = complete_sbazar_form(
            transport,
            title=title,
            description=description,
            price=clean_price,
            category=category or "",
            photo_names=[path.name for path in files],
            steps=steps,
            errors=errors,
            seller_phone=seller_phone,
        )

    except BrokerMaintenanceError:
        errors.append("Телефон занят окном обслуживания.")
    except AndroidBridgeError as exc:
        log.warning("sbazar android publish failed: %s", exc)
        errors.append(f"Ошибка Android-моста SBazar: {exc}")
    finally:
        transport.end()

    found = re.search(r"/inzerat/(\d+)", final_url or "")
    external_id = found.group(1) if found else ""
    ok = bool(final_url) if not dry_run else not errors
    return _make_result(ok, steps, errors, evidence, dry_run, item_code, final_url, external_id)


def _make_result(
    ok: bool, steps: list[str], errors: list[str], evidence: str, dry_run: bool,
    item_code: str, final_url: str, external_id: str = "",
) -> dict[str, Any]:
    return {
        "ok": ok, "steps": steps, "errors": errors, "evidence_path": evidence, "final_url": final_url,
        "external_id": external_id, "dry_run": dry_run, "channel": "android", "item_code": item_code,
        "timestamp": datetime.now(UTC).isoformat(),
    }
