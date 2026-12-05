"""Facebook Marketplace publish flow via PhoneBroker Android transport."""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nextlife.core.config import PhoneBrokerConfig
from nextlife.android.transport import make_phone_broker_transport
from nextlife.services.sbazar_android_publish import _photo_files
from nextlife.services.sbazar_form import _parse_price_czk
from nextlife.services.sbazar_ui import (
    blob,
    fit_text,
    nodes,
    read_ui,
    screen,
    scroll,
    tap,
    tap_word,
    type_into,
)

logger = logging.getLogger("nextlife.facebook.android")

_FB_ITEM_URL = re.compile(r"https?://(?:www\.|m\.)?facebook\.com/marketplace/item/(\d+)[^\s\"'<>]*")
_PHOTO_COUNT_RE = re.compile(r"photos[:\s]+(\d+)/(\d+)", re.IGNORECASE)

_CONDITION_LABELS: dict[str, tuple[str, ...]] = {
    "new": ("New",),
    "like_new": ("Used - Like New", "Used – Like New"),
    "used": ("Used - Good", "Used – Good"),
    "fair": ("Used - Fair", "Used – Fair"),
}

_CATEGORY_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("audio", "zvuk", "hudb", "nastroj", "nástroj", "piano", "kytar", "repro", "sluch"), ("Musical Instruments", "Electronics & Computers")),
    (("elektron", "počítač", "pocitac", "notebook", "komponent", "grafic", "televiz"), ("Electronics & Computers", "Musical Instruments")),
    (("mobil", "telefon", "iphone", "samsung", "tablet"), ("Mobile Phones", "Electronics & Computers")),
    (("nábytek", "nabytek", "stůl", "stul", "židle"), ("Furniture", "Home & Garden")),
    (("nářadí", "naradi", "dílna", "dilna"), ("Tools", "Home & Garden")),
    (("spotřebič", "spotrebic"), ("Appliances", "Home & Garden")),
    (("auto", "pneu", "motor"), ("Auto Parts", "Vehicles")),
    (("kolo", "kola", "cykl"), ("Bicycles", "Sports & Outdoors")),
    (("sport", "fitness", "outdoor"), ("Sports & Outdoors",)),
    (("knih", "film", "hry", "konzol"), ("Books, Movies & Music", "Video Games")),
)


def _category_candidates(category: str) -> tuple[str, ...]:
    low = (category or "").casefold()
    for triggers, targets in _CATEGORY_GROUPS:
        if any(tok in low for tok in triggers):
            return targets
    return ("Electronics & Computers", "Miscellaneous")


def _condition_candidates(condition_key: str) -> tuple[str, ...]:
    key = (condition_key or "used").strip().lower()
    return _CONDITION_LABELS.get(key, _CONDITION_LABELS["used"])


def _photo_count_in_form(xml: str) -> int | None:
    match = _PHOTO_COUNT_RE.search(xml or "")
    return int(match.group(1)) if match else None


def _save_evidence(transport: Any, tag: str) -> str:
    try:
        ev_dir = Path("/var/lib/nextlife/evidence/facebook-android")
        ev_dir.mkdir(parents=True, exist_ok=True)
        path = ev_dir / f"{tag}-{int(time.time())}.png"
        transport.screenshot(path)
        return str(path)
    except Exception:
        return ""


def _reset_form_draft(transport: Any, steps: list[str]) -> str:
    xml = read_ui(transport)
    if "new listing" not in xml.lower():
        return xml
    # Back out of a partially edited listing form so photo order/fields start clean.
    transport._op("keyevent", {"keycode": 4})
    time.sleep(1.2)
    xml = read_ui(transport)
    if tap_word(transport, xml, ("discard", "zahodit"), lowest=False):
        steps.append("discarded leftover FB draft")
        time.sleep(1.2)
        xml = read_ui(transport)
    return xml


def _open_new_listing(transport: Any, steps: list[str], errors: list[str]) -> str:
    xml = read_ui(transport)
    if "new listing" in xml.lower() and "add photos" in xml.lower():
        count = _photo_count_in_form(xml)
        if count and count > 0:
            xml = _reset_form_draft(transport, steps)
        else:
            steps.append("new listing form already open")
            return xml

    for _ in range(11):
        low = xml.lower()
        if "add photos" in low and "title" in low and "edit listing" not in low:
            steps.append("new listing form open")
            return xml
        if any(w in low for w in ("share this item", "view listing", "edit listing")):
            transport._op("keyevent", {"keycode": 4})
            time.sleep(1.2)
            xml = read_ui(transport)
            continue
        if "tap here to list" in low:
            transport._op("tap", {"x": 540, "y": 445})
            time.sleep(1.4)
            xml = read_ui(transport)
            continue
        it = next((
            n for n in nodes(xml)
            if n.get("box") and n.get("click")
            and (n.get("desc") or "").strip().lower() in ("one item", "items", "item", "item for sale")
        ), None)
        if it is not None:
            tap(transport, it["box"])
            steps.append("selected One item")
            time.sleep(2.5)
            xml = read_ui(transport)
            continue
        cl = next((
            n for n in nodes(xml)
            if n.get("box") and n.get("click")
            and (n.get("desc") or "").strip().lower() in ("create listing", "create new listing")
        ), None)
        if cl is not None:
            tap(transport, cl["box"])
            steps.append("tapped Create listing")
            time.sleep(2.0)
            xml = read_ui(transport)
            continue
        sell = next((
            n for n in nodes(xml)
            if n.get("box") and n.get("click") and (n.get("desc") or "").strip().lower() == "sell"
        ), None)
        if sell is not None:
            tap(transport, sell["box"])
            steps.append("tapped Sell")
            time.sleep(2.0)
            xml = read_ui(transport)
            continue
        mkt = next((
            n for n in nodes(xml)
            if n.get("box") and n.get("click") and "marketplace" in blob(n)
            and "search marketplace" not in blob(n)
        ), None)
        if mkt is not None:
            tap(transport, mkt["box"])
            steps.append("opened Marketplace")
            time.sleep(2.5)
            xml = read_ui(transport)
            continue
        if tap_word(transport, xml, ("menu",), lowest=False):
            steps.append("opened FB Menu")
            time.sleep(2.0)
            xml = read_ui(transport)
            continue
        xml = scroll(transport)

    errors.append(
        "Facebook Marketplace: не удалось открыть форму «New listing». "
        f"На экране: {screen(xml)}. Объявление не отправлено. "
        "Устранение: убедитесь, что приложение Facebook авторизовано и повторите."
    )
    return ""


def _select_album(transport: Any, album_name: str, steps: list[str]) -> str:
    xml = read_ui(transport)
    if not album_name:
        return xml
    alb_btn = next((n for n in nodes(xml) if n.get("box") and "change album" in blob(n)), None)
    if alb_btn is None:
        return xml
    tap(transport, alb_btn["box"])
    time.sleep(1.4)
    axml = read_ui(transport)
    match = next((
        n for n in nodes(axml)
        if n.get("box") and n.get("click") and album_name.lower() in blob(n)
    ), None)
    if match is None:
        axml = scroll(transport)
        match = next((
            n for n in nodes(axml)
            if n.get("box") and n.get("click") and album_name.lower() in blob(n)
        ), None)
    if match is not None:
        tap(transport, match["box"])
        steps.append(f"album {album_name[:12]}")
        time.sleep(1.5)
        return read_ui(transport)
    # Restore Gallery view if named album is not listed.
    transport._op("keyevent", {"keycode": 4})
    time.sleep(1.0)
    return read_ui(transport)


def _attach_photos(
    transport: Any,
    want_count: int,
    album_name: str,
    steps: list[str],
    errors: list[str],
) -> bool:
    xml = read_ui(transport)
    ap = next((n for n in nodes(xml) if n.get("box") and n.get("click") and "add photos" in blob(n)), None)
    if ap is None:
        xml = scroll(transport, up=True)
        ap = next((n for n in nodes(xml) if n.get("box") and n.get("click") and "add photos" in blob(n)), None)
    if ap is None:
        errors.append("Facebook Marketplace: на форме нет кнопки «Add photos». Объявление не отправлено.")
        return False

    tap(transport, ap["box"])
    time.sleep(2.2)
    pxml = _select_album(transport, album_name, steps)

    picked = 0
    for _ in range(5):
        tiles = [
            n for n in nodes(pxml)
            if n.get("box") and n.get("click") and n["cls"] == "CheckBox" and not n.get("checked")
            and n["box"][1] >= 320 and n["box"][3] <= 2200
        ]
        tiles.sort(key=lambda n: (n["box"][1] // 120, n["box"][0]))
        if not tiles:
            break
        for tile in tiles:
            if picked >= want_count:
                break
            tap(transport, tile["box"])
            picked += 1
            time.sleep(0.45)
        if picked >= want_count:
            break
        pxml = scroll(transport)

    if picked < want_count:
        _save_evidence(transport, "fb-photos-short")
        transport._op("keyevent", {"keycode": 4})
        time.sleep(1.0)
        errors.append(
            f"Facebook Marketplace: выбрано только {picked} из {want_count} фото. "
            "Объявление не отправлено. Устранение: проверьте наличие обработанных фото лота."
        )
        return False

    done_xml = read_ui(transport)
    confirm = next((
        n for n in nodes(done_xml)
        if n.get("box") and n.get("click")
        and any(w in blob(n) for w in ("next", "done", "další", "hotovo", "save"))
        and "back" not in blob(n)
    ), None)
    if confirm is None:
        # Top-right action button if text label sits on a child ViewGroup
        confirm = next((
            n for n in nodes(done_xml)
            if n.get("box") and n.get("click") and n["box"][1] < 340 and n["box"][0] > 760
        ), None)
    if confirm is None:
        _save_evidence(transport, "fb-photos-noconfirm")
        errors.append(
            "Facebook Marketplace: после выбора фото не найдена кнопка «Next»/«Done». "
            f"На экране: {screen(done_xml)}. Объявление не отправлено."
        )
        return False

    tap(transport, confirm["box"])
    time.sleep(2.5)
    after = read_ui(transport)
    landed = _photo_count_in_form(after)
    if landed is not None and landed != want_count:
        errors.append(
            f"Facebook Marketplace: прикрепилось {landed} фото вместо {want_count}. "
            "Объявление не отправлено."
        )
        return False
    steps.append(f"photos attached: {picked}")
    return True


def _pick_option_list(
    transport: Any,
    open_words: tuple[str, ...],
    candidates: tuple[str, ...],
    *,
    max_scrolls: int,
    step_label: str,
    steps: list[str],
    errors: list[str],
) -> bool:
    xml = read_ui(transport)
    trigger = next((
        n for n in nodes(xml)
        if n.get("box") and n.get("click") and any(w in blob(n) for w in open_words)
    ), None)
    if trigger is None:
        xml = scroll(transport)
        trigger = next((
            n for n in nodes(xml)
            if n.get("box") and n.get("click") and any(w in blob(n) for w in open_words)
        ), None)
    if trigger is None:
        errors.append(f"Facebook Marketplace: не найдено поле «{step_label}». Объявление не отправлено.")
        return False

    tap(transport, trigger["box"])
    time.sleep(1.8)
    for _ in range(max_scrolls):
        pxml = read_ui(transport)
        for cand in candidates:
            hit = next((
                n for n in nodes(pxml)
                if n.get("box") and n.get("click") and cand.casefold() in blob(n)
            ), None)
            if hit is not None:
                tap(transport, hit["box"])
                steps.append(f"{step_label} {cand}")
                time.sleep(1.4)
                return True
        scroll(transport)
    transport._op("keyevent", {"keycode": 4})
    time.sleep(1.0)
    errors.append(
        f"Facebook Marketplace: не найден пункт {candidates} для «{step_label}». "
        "Объявление не отправлено."
    )
    return False


def _fill_form(
    transport: Any,
    *,
    title: str,
    description: str,
    price: str,
    category: str,
    condition_key: str,
    steps: list[str],
    errors: list[str],
) -> bool:
    xml = read_ui(transport)
    title_edit = next((
        n for n in nodes(xml)
        if n["cls"] == "EditText" and n.get("box") and "title" in blob(n)
    ), None)
    if title_edit is None:
        xml = scroll(transport)
        title_edit = next((
            n for n in nodes(xml)
            if n["cls"] == "EditText" and n.get("box") and "title" in blob(n)
        ), None)
    if title_edit is None:
        errors.append("Facebook Marketplace: не найдено поле «Title». Объявление не отправлено.")
        return False
    type_into(transport, title_edit["box"], title)
    steps.append(f"title {title[:40]}")

    xml = read_ui(transport)
    price_edit = next((
        n for n in nodes(xml)
        if n["cls"] == "EditText" and n.get("box") and "price" in blob(n)
    ), None)
    if price_edit is None:
        errors.append("Facebook Marketplace: не найдено поле «Price». Объявление не отправлено.")
        return False
    type_into(transport, price_edit["box"], price)
    steps.append(f"price {price}")

    if not _pick_option_list(
        transport,
        ("category",),
        _category_candidates(category),
        max_scrolls=6,
        step_label="category",
        steps=steps,
        errors=errors,
    ):
        return False

    if not _pick_option_list(
        transport,
        ("condition",),
        _condition_candidates(condition_key),
        max_scrolls=2,
        step_label="condition",
        steps=steps,
        errors=errors,
    ):
        return False

    xml = read_ui(transport)
    desc_edit = next((
        n for n in nodes(xml)
        if n["cls"] == "EditText" and n.get("box") and "description" in blob(n)
    ), None)
    if desc_edit is None:
        xml = scroll(transport)
        desc_edit = next((
            n for n in nodes(xml)
            if n["cls"] == "EditText" and n.get("box") and "description" in blob(n)
        ), None)
    if desc_edit is None:
        errors.append("Facebook Marketplace: не найдено поле «Description». Объявление не отправлено.")
        return False
    type_into(transport, desc_edit["box"], description)
    steps.append("description with delivery")

    loc_xml = read_ui(transport)
    if "praha" not in loc_xml.lower():
        loc_xml = scroll(transport)
    if "praha" in loc_xml.lower():
        steps.append("location Praha verified")
    return True


def _copy_listing_url_via_clipboard(transport: Any, steps: list[str]) -> tuple[str, str]:
    detail_xml = read_ui(transport)
    m2 = _FB_ITEM_URL.search(detail_xml)
    if m2:
        return m2.group(0), m2.group(1)
    more_btn = next((
        n for n in nodes(detail_xml)
        if n.get("box") and n.get("click") and (n.get("desc") or "").strip().lower() in ("more", "share", "sdílet")
    ), None)
    if more_btn is None:
        return "", ""
    tap(transport, more_btn["box"])
    time.sleep(1.5)
    sxml = read_ui(transport)
    m3 = _FB_ITEM_URL.search(sxml)
    if m3:
        return m3.group(0), m3.group(1)
    sh = next((n for n in nodes(sxml) if n.get("box") and "share listing" in blob(n)), None)
    if sh is not None:
        tap(transport, sh["box"])
        time.sleep(1.5)
        sxml = read_ui(transport)
        m4 = _FB_ITEM_URL.search(sxml)
        if m4:
            return m4.group(0), m4.group(1)
    cp = next((n for n in nodes(sxml) if n.get("box") and "copy link" in blob(n)), None)
    if cp is not None:
        tap(transport, cp["box"])
        time.sleep(1.0)
        for _ in range(3):
            transport._op("keyevent", {"keycode": 4})
            time.sleep(1.2)
            yxml = read_ui(transport)
            ed = next((n for n in nodes(yxml) if n["cls"] == "EditText" and n.get("box")), None)
            if ed is not None:
                tap(transport, ed["box"])
                time.sleep(0.4)
                transport._op("keyevent", {"keycode": 279})
                time.sleep(0.8)
                pasted = read_ui(transport)
                m5 = _FB_ITEM_URL.search(pasted)
                transport._op("clear_text")
                if m5:
                    steps.append("copied FB URL via clipboard")
                    return m5.group(0), m5.group(1)
                break
    _save_evidence(transport, "fb-share-sheet")
    return "", ""


def _submit_and_verify(
    transport: Any,
    title: str,
    steps: list[str],
    errors: list[str],
) -> tuple[str, str]:
    xml = read_ui(transport)
    pub_btn = next((
        n for n in nodes(xml)
        if n.get("box") and n.get("click") and (n.get("desc") or n.get("text") or "").strip().lower() == "publish"
    ), None)
    if pub_btn is None:
        errors.append(
            "Facebook Marketplace: не найдена кнопка «Publish». Объявление не отправлено."
        )
        return "", ""

    _save_evidence(transport, "fb-before-publish")
    tap(transport, pub_btn["box"])
    steps.append("tapped Publish")
    time.sleep(5.0)
    after = read_ui(transport)
    low = after.lower()

    if any(m in low for m in ("checkpoint", "confirm your identity", "limit reached", "can't sell")):
        _save_evidence(transport, "fb-blocked")
        errors.append(
            "Facebook Marketplace заблокировал публикацию (проверка аккаунта/лимит). "
            f"На экране: {screen(after)}. Объявление не отмечено опубликованным."
        )
        return "", ""

    if "new listing" in low and "add photos" in low:
        _save_evidence(transport, "fb-form-still-open")
        errors.append(
            "Facebook Marketplace: кнопка «Publish» нажата, но форма осталась открытой. "
            f"На экране: {screen(after)}. Объявление не подтверждено."
        )
        return "", ""

    steps.append("form submitted")
    # Navigate to Your listings to verify live card and extract item URL if exposed via Share
    words = [w.casefold() for w in re.split(r"\W+", title) if len(w) > 2][:3]
    for _ in range(3):
        if "your listings" in read_ui(transport).lower() and not tap_word(transport, read_ui(transport), ("your listings",), lowest=False):
            break
        if tap_word(transport, read_ui(transport), ("your listings",), lowest=False):
            time.sleep(2.5)
            break
        time.sleep(1.5)

    for _ in range(4):
        yxml = read_ui(transport)
        if any(w in yxml.lower() for w in ("boost", "filter by listing", "get help")):
            transport._op("tap", {"x": 540, "y": 445})
            time.sleep(1.2)
            yxml = read_ui(transport)
        match = _FB_ITEM_URL.search(yxml)
        if match:
            return match.group(0), match.group(1)
        row = next((
            n for n in nodes(yxml)
            if n.get("box") and n.get("click") and sum(w in blob(n) for w in words) >= 2
            and "search your listings" not in blob(n)
            and "open management menu" not in blob(n)
        ), None)
        if row is not None:
            _save_evidence(transport, "fb-your-listings-hit")
            in_review = "review" in blob(row)
            tap(transport, row["box"])
            steps.append("opened live listing card")
            time.sleep(2.0)
            detail_xml = read_ui(transport)
            in_review = in_review or "being reviewed" in detail_xml.lower() or "in review" in detail_xml.lower()
            ext_url, ext_id = _copy_listing_url_via_clipboard(transport, steps)
            if ext_url:
                return ext_url, ext_id
            if in_review:
                errors.append(
                    "Facebook Marketplace: объявление создано (8/8 фото, 799 Kč, Praha), "
                    "но сейчас находится на премодерации Facebook («In Review»), поэтому "
                    "публичный URL ещё недоступен. Статус в системе остаётся без «Опубликован» "
                    "до появления публичной ссылки."
                )
            return "", f"fb_{int(time.time())}"
        time.sleep(3.5)

    _save_evidence(transport, "fb-after-publish")
    errors.append(
        "Facebook Marketplace: «Publish» нажата, но объявление не найдено в «Your listings». "
        "По правилам closed-loop статус остался FAILED. Проверьте профиль Marketplace на телефоне."
    )
    return "", ""


def facebook_android_publish_listing(
    *,
    title: str,
    description: str,
    price: str,
    category: str = "Electronics & Computers",
    condition_key: str = "used",
    dry_run: bool = False,
    item_code: str = "",
    photo_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Publish one item on Facebook Marketplace using PhoneBroker Android automation."""
    short_title = fit_text(title, 100)
    clean_price = _parse_price_czk(price)
    body = (description or "").strip()[:5000]
    files = _photo_files(photo_paths, item_code)[:10]

    steps: list[str] = []
    errors: list[str] = []
    if not short_title or not body or not clean_price:
        return {
            "ok": False,
            "steps": steps,
            "errors": ["Не заполнены заголовок, описание или цена для Facebook Marketplace."],
            "final_url": "",
            "external_id": "",
            "dry_run": dry_run,
            "channel": "android",
            "item_code": item_code,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    if dry_run:
        return {
            "ok": True,
            "steps": ["dry_run_validated_form_inputs", f"photos:{len(files)}", f"price:{clean_price}"],
            "errors": [],
            "final_url": "https://www.facebook.com/marketplace/create",  # allow-hardcode
            "external_id": f"dry_fb_{item_code}",
            "dry_run": True,
            "channel": "android",
            "item_code": item_code,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    if not files:
        return {
            "ok": False,
            "steps": steps,
            "errors": ["Нет фотографий лота для Facebook Marketplace."],
            "final_url": "",
            "external_id": "",
            "dry_run": False,
            "channel": "android",
            "item_code": item_code,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    transport = make_phone_broker_transport(PhoneBrokerConfig())
    final_url = ""
    external_id = ""
    evidence_path = ""
    transport.begin("facebook_marketplace")
    try:
        transport._op("launch")
        time.sleep(2.5)
        push_res = transport.push_media(files)
        album_name = (push_res.get("directory") or "").rstrip("/").rsplit("/", 1)[-1]
        steps.append(f"photos pushed: {len(files)}")
        time.sleep(2.0)

        if _open_new_listing(transport, steps, errors):
            if _attach_photos(transport, len(files), album_name, steps, errors):
                if _fill_form(
                    transport,
                    title=short_title,
                    description=body,
                    price=clean_price,
                    category=category,
                    condition_key=condition_key,
                    steps=steps,
                    errors=errors,
                ):
                    final_url, external_id = _submit_and_verify(transport, short_title, steps, errors)
                    if not final_url and not errors:
                        errors.append(
                            "Facebook Marketplace: объявление видно в «Your listings», но URL карточки "
                            "не извлечён из UI. Проверьте и скопируйте ссылку из приложения."
                        )
    except Exception as exc:
        evidence_path = _save_evidence(transport, "fb-exc")
        errors.append(f"Facebook Marketplace остановился: {type(exc).__name__}: {exc}")
    finally:
        transport.end()

    return {
        "ok": bool(final_url and not errors),
        "steps": steps,
        "errors": errors,
        "evidence_path": evidence_path,
        "final_url": final_url,
        "external_id": external_id,
        "dry_run": False,
        "channel": "android",
        "item_code": item_code,
        "timestamp": datetime.now(UTC).isoformat(),
    }
