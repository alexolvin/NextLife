"""Bazoš publish through the official Android app (PhoneBroker).

The web form asks for an SMS about every 40 minutes. The app on the
verified profile does not. ``dry_run=True`` fills the form and leaves.
``dry_run=False`` taps ADD AD only after photos are attached. Closing
the form is not success: that screen has not been mapped, so the
listing is not recorded as published.

``access_mode`` stays DIRECT. The web publisher remains the default.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ElementTree
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nextlife.android.errors import AndroidBridgeError, BrokerMaintenanceError
from nextlife.android.transport import make_phone_broker_transport
from nextlife.core.config import get_data_dir, load_config
from nextlife.services.bazos_publish import (
    _fold,
    category_path_error,
    parse_category,
    resolve_category_path,
)
from nextlife.services.llm_filter import get_secrets
from nextlife.services.localize import fit_title

log = logging.getLogger("nextlife.bazos_android")

# Short labels on the app's section screen (scrolled list, app 2.26.1).
# The config tree uses the long web names ("PC a IT"); the app does not.
SECTION_LABELS: dict[str, str] = {
    "auto": "Auto",
    "deti": "Děti",
    "dum": "Dům a zahrada",
    "elektro": "Elektro",
    "foto": "Foto",
    "hudba": "Hudba",
    "knihy": "Knihy",
    "mobil": "Mobily",
    "motorky": "Motorky",
    "nabytek": "Nábytek",
    "obleceni": "Oblečení",
    "ostatni": "Ostatní",
    "pc": "PC",
    "prace": "Práce",
    "reality": "Reality",
    "sluzby": "Služby",
    "sport": "Sport",
    "stroje": "Stroje",
    "vstupenky": "Vstupenky",
    "zvirata": "Zvířata",
}

Box = tuple[int, int, int, int]


def section_label(top: str) -> str | None:
    """App section label for a category-tree key, or None when unmapped."""
    return SECTION_LABELS.get((top or "").strip().lower())


def rubric_label(top: str, sub: str) -> str | None:
    """Exact rubric label from the category tree. Prefix ties are not a match."""
    from nextlife.services.bazos_publish import _category_tree

    needle = _fold(sub)
    if not needle:
        return None
    for node in _category_tree():
        if str(node.get("top") or "").strip().lower() != (top or "").strip().lower():
            continue
        exact = [str(item) for item in (node.get("subs") or []) if _fold(str(item)) == needle]
        if len(exact) == 1:
            return exact[0]
        return None
    return None


def visible_texts(xml: str) -> list[str]:
    seen: list[str] = []
    for node in _nodes(xml):
        for raw in (node["text"], node["desc"]):
            item = (raw or "").strip()
            if item and item not in seen:
                seen.append(item)
    return seen


def photo_descs(xml: str) -> list[str]:
    """System photo-picker rows. The same caption can repeat for one minute."""
    return [desc for desc, _ in photo_tiles(xml)]


def photo_tiles(xml: str) -> list[tuple[str, Box]]:
    """Picker rows as ``(content-desc, bounds)`` in dump order."""
    tiles: list[tuple[str, Box]] = []
    for node in _nodes(xml):
        box = node["bounds"]
        if node["desc"].startswith("Photo taken on ") and box:
            tiles.append((node["desc"], box))
    return tiles


def new_photo_descs(before: list[str], after: list[str]) -> list[str]:
    """Captions present in ``after`` beyond the multiset of ``before``."""
    leftover: Counter[str] = Counter(before)
    fresh: list[str] = []
    for desc in after:
        if leftover[desc]:
            leftover[desc] -= 1
        else:
            fresh.append(desc)
    return fresh


def fresh_photo_boxes(
    before: list[tuple[str, Box]],
    after: list[tuple[str, Box]],
) -> list[Box]:
    """Bounds of picker rows that are new files, not the photos already there.

    The probe grid did not change after ``push_media``: the same caption and
    the same bounds mean those rows are the old files, and the result is
    empty. A shared caption is returned only at a bounds that was not on the
    previous screen, and only when that number matches how many captions
    were added. A scrolled grid, where every bounds moved, is refused.
    """
    before_counts: Counter[str] = Counter(desc for desc, _box in before)
    after_counts: Counter[str] = Counter(desc for desc, _box in after)
    before_boxes = {box for _desc, box in before}
    growth = sum(max(0, count - before_counts[desc]) for desc, count in after_counts.items())
    if growth == 0:
        return []
    candidates = [
        box
        for desc, box in after
        if box not in before_boxes and after_counts[desc] > before_counts[desc]
    ]
    if len(candidates) != growth:
        return []
    return candidates


def gallery_confirm_label(xml: str) -> str | None:
    """The picker button that finishes the selection. Not the bottom-nav Add."""
    for item in visible_texts(xml):
        if re.fullmatch(r"Add \(\d+\)", item) or item in {"Done", "DONE"}:
            return item
    return None


def submit_outcome(xml: str) -> str:
    """What the screen after ADD AD means."""
    shown = visible_texts(xml)
    blob = " ".join(shown).lower()
    # NB: bare "over" is NOT a marker — it matched the on-form label
    # "Overwrite my user profile data" and misread a still-open form as an SMS
    # verification step. Real SMS prompts say "kód"/"oveř"/"verify".
    # The definitive success screen ("Done, your ad will be active in 10
    # minutes" / "SHOW AD") must win over any transient "verify"/kód text on
    # intermediate confirmation frames, otherwise a settling submit is misread
    # as an SMS code request (the success frame appears ~4-6s after ADD AD).
    if "active in" in blob or "show ad" in blob:
        return "published"
    if any(m in blob for m in ("sms", "kód", "oveř", "ověř", "verification", "verify")):
        return "sms_verification"
    if any(m in blob for m in ("done", "active in", "top bid", "share", "sdílet", "hotovo", "moje inzeráty", "úspěšn", "vložen", "topovat")):
        return "published"
    # A pre-submit confirm frame ("Overwrite my user profile data with the
    # contact data from the ad") needs one more ADD AD tap to actually publish.
    if "overwrite my user profile data" in blob:
        return "confirm_overwrite"
    if screen_kind(xml) == "form" or "ADD AD" in shown:
        return "form_open"
    return "unrecognized"


def screen_kind(xml: str) -> str:
    """Classify a Bazoš app dump. Unknown screens are not acted on."""
    shown = visible_texts(xml)
    blob = " ".join(shown)
    if any(m in blob.lower() for m in ("done. your ad will be active", "10 times more people", "sdílet")):
        return "home"
    if "permission_deny_and_dont_ask_again_button" in xml and "Ad submitting" not in shown:
        return "notification"
    if "Choose from gallery" in shown and "Take a picture" in shown:
        return "photo_sheet"
    if "Drag & drop to rearrange" in blob or "Drag &amp; drop to rearrange" in xml:
        return "photos"
    if (
        "Bazos will only have access" in blob
        or ("Drag handle" in shown and "Photo taken on " in xml)
        or "com.google.android.photopicker" in xml
    ):
        return "gallery"
    if (
        "Use current location" in shown
        or "You have not searched for anything yet" in shown
        or "did not match any results" in blob
        or ("Location" in blob and "Back" in shown)
        or ("Praha" in shown and "Back" in shown)
        or ("republika" in blob.lower() and "Back" in shown)
    ):
        return "zip"
    if "All sections" in shown and "Sections" in shown:
        return "sections"
    if "All categories" in shown and "Categories" in shown:
        return "categories"
    if "CONTINUE" in shown or "UNDERSTOOD" in shown:
        return "scam"
    if "permission_deny_button" in xml and "Ad submitting" not in shown:
        return "location_permission"
    if "Ad submitting" in shown:
        return "form"
    if "bottom_nav_new_ad" in xml:
        return "home"
    return "unknown"


def field_roles(xml: str) -> dict[str, dict[str, Any]]:
    """Title, description and price EditTexts on the top of the ad form.

    Hints are not in the accessibility tree. The description row carries
    the voice-recording control; the price row carries «Choose another option».
    """
    edits = [node for node in _nodes(xml) if node["cls"] == "EditText" and node["bounds"]]
    roles: dict[str, dict[str, Any]] = {}
    choose = next((n for n in _nodes(xml) if n["text"] == "Choose another option" and n["bounds"]), None)
    voice = next(
        (
            n
            for n in _nodes(xml)
            if n["bounds"] and (n["text"] == "Start voice recording" or n["desc"] == "Start voice recording")
        ),
        None,
    )
    if choose and choose["bounds"]:
        cy = _center(choose["bounds"])[1]
        near = [edit for edit in edits if abs(_center(edit["bounds"])[1] - cy) < 140]
        if len(near) == 1:
            roles["price"] = near[0]
    if voice and voice["bounds"]:
        vy = _center(voice["bounds"])[1]
        near = [edit for edit in edits if abs(_center(edit["bounds"])[1] - vy) < 90]
        if len(near) == 1:
            roles["description"] = near[0]
    if "description" in roles:
        top_edge = roles["description"]["bounds"][1]
        above = [edit for edit in edits if edit["bounds"][3] <= top_edge + 20]
        above.sort(key=lambda edit: edit["bounds"][1])
        if above:
            roles["title"] = above[-1]
    elif len(edits) >= 2:
        loc = next((n for n in _nodes(xml) if "Location" in (n.get("text") or "") and n["bounds"]), None)
        zip_top = loc["bounds"][1] if loc else (roles.get("price", {}).get("bounds", [0, 9999])[1])
        above_zip = [e for e in edits if e["bounds"][3] <= zip_top + 30]
        above_zip.sort(key=lambda e: e["bounds"][1])
        if len(above_zip) >= 2:
            roles["title"] = above_zip[0]
            roles["description"] = above_zip[1]
        elif len(above_zip) == 1:
            roles["title"] = above_zip[0]
    return roles


def discard_label(xml: str) -> str | None:
    """Label of a discard button. The app's leave dialog uses LEAVE, not Discard."""
    texts = visible_texts(xml)
    folded = {_fold(text): text for text in texts}
    for key in ("discard", "dontsave", "donotsave", "deletedraft"):
        if key in folded:
            return folded[key]
    blob = " ".join(texts).lower()
    if "draft will be removed" in blob or blob.startswith("leaving ad") or "leaving ad" in blob:
        if "LEAVE" in texts:
            return "LEAVE"
    return None


def broker_platform(platform: str) -> str:
    """PhoneBroker knows the Ackee app only as bazos_cz.

    bazos.sk is a portal inside that app, not a second platform key.
    """
    if platform in {"bazos_cz", "bazos_sk", "bazos_at", "bazos_pl"}:
        return "bazos_cz"
    return platform


def portal_label(platform: str) -> str:
    return {
        "bazos_sk": "Bazos.sk",
        "bazos_at": "Bazos.at",
        "bazos_pl": "Bazos.pl",
    }.get(platform, "Bazos.cz")


def _tap_exact(transport: Any, label: str) -> bool:
    xml = _read_ui(transport)
    if _tap_text(transport, label):
        return True
    for node in _nodes(xml):
        if node.get("text") == label and node.get("bounds"):
            _tap_box(transport, node["bounds"])
            return True
    return False


def _back_to_nav(transport: Any) -> None:
    for _ in range(4):
        xml = _read_ui(transport)
        if "bottom_nav_new_ad" in xml and "Change portal" not in visible_texts(xml):
            return
        _key_back(transport)
        time.sleep(0.7)


def _ensure_portal(transport: Any, platform: str, steps: list[str], errors: list[str]) -> bool:
    """Select Bazos.cz or Bazos.sk in Settings → Portal. Do not guess a missing row."""
    wanted = portal_label(platform)
    transport._tap_selector("resource-id=cz.ackee.bazos:id/bottom_nav_profile")
    time.sleep(1.2)
    xml_prof = _read_ui(transport)
    leaving = discard_label(xml_prof)
    if leaving:
        _tap_text(transport, leaving)
        time.sleep(1.0)
        transport._tap_selector("resource-id=cz.ackee.bazos:id/bottom_nav_profile")
        time.sleep(1.2)
    if not _tap_exact(transport, "App settings"):
        errors.append(
            "В профиле Bazoš нет пункта «App settings». Портал не переключён, объявление не отправлено. "
            "Устранение: откройте профиль приложения и проверьте настройки."
        )
        return False
    time.sleep(1.0)
    shown = visible_texts(_read_ui(transport))
    current = next((name for name in ("Bazos.cz", "Bazos.sk", "Bazos.at", "Bazos.pl") if name in shown), "")
    if "Portal" in shown and current == wanted and "Change portal" not in shown:
        steps.append(f"portal already {wanted}")
        _back_to_nav(transport)
        return True
    if not current or not _tap_exact(transport, current):
        errors.append(
            "На экране настроек Bazoš нет значения портала. Объявление не отправлено. "
            "Устранение: откройте Settings → Portal."
        )
        _back_to_nav(transport)
        return False
    time.sleep(1.0)
    options = [item for item in visible_texts(_read_ui(transport)) if item.startswith("Bazos.")]
    if wanted not in options:
        errors.append(
            f"Приложение Bazoš не предлагает портал «{wanted}». "
            f"На экране «Change portal» есть: {', '.join(options) or 'пусто'}. "
            "Объявление не отправлено. Устранение: выберите портал вручную, если он появится в списке."
        )
        _back_to_nav(transport)
        return False
    if not _tap_exact(transport, wanted):
        errors.append(
            f"Портал «{wanted}» виден, но нажать его не удалось. Объявление не отправлено."
        )
        _back_to_nav(transport)
        return False
    steps.append(f"portal was {current}")
    steps.append(f"portal set to {wanted}")
    time.sleep(1.0)
    _back_to_nav(transport)
    return True


def _restore_portal(transport: Any, steps: list[str], errors: list[str]) -> None:
    """Put the app portal back when the ad was not submitted."""
    was = next((step.split("portal was ", 1)[1] for step in steps if step.startswith("portal was ")), "")
    if not was:
        return
    target = {"Bazos.sk": "bazos_sk", "Bazos.at": "bazos_at", "Bazos.pl": "bazos_pl"}.get(was, "bazos_cz")
    _back_to_nav(transport)
    if _ensure_portal(transport, target, steps, errors):
        steps.append(f"portal restored to {was}")
    else:
        errors.append(
            f"Не удалось вернуть портал «{was}». "
            "Устранение: откройте App settings → Portal и выберите его вручную."
        )


def bazos_android_publish_listing(
    *,
    title: str,
    description: str,
    price: str,
    category: str = "",
    location: str = "",
    seller_name: str = "",
    dry_run: bool = False,
    item_code: str = "",
    photo_paths: list[str] | None = None,
    platform: str = "bazos_cz",
) -> dict[str, Any]:
    """Fill a Bazoš ad in the Android app.

    ``dry_run=True`` fills the form, attaches photos when the lot has them,
    and backs out without tapping ADD AD. ``dry_run=False`` taps ADD AD only
    after those photos are attached. A listing without photos is refused.
    """
    steps: list[str] = []
    errors: list[str] = []
    # Bazoš types the title via Gboard (parens and diacritics get dropped or
    # mangled) and the ad-title field is short, so fit a clean, compact title
    # up front; the same value feeds the post-publish URL search.
    title = fit_title(title, 40, "cs")
    path_error = category_path_error(category)
    if path_error:
        return _result(False, steps, [path_error], dry_run=dry_run)
    top, sub = parse_category(resolve_category_path(category) or category)
    label = section_label(top)
    rubric = rubric_label(top, sub)
    if label is None:
        return _result(
            False,
            steps,
            [
                f"Раздела «{top}» нет на экране разделов приложения Bazoš. "
                "Устранение: укажите раздел из дерева категорий."
            ],
            dry_run=dry_run,
        )
    if rubric is None:
        return _result(
            False,
            steps,
            [
                f"Рубрики «{sub}» нет в разделе «{top}». "
                f"Устранение: на шаге 3 укажите «{top}/» и точное название из дерева."
            ],
            dry_run=dry_run,
        )
    if not (title or "").strip() or not (description or "").strip() or not re.search(r"\d", price or ""):
        return _result(
            False,
            steps,
            [
                "Не заполнены заголовок, текст или цена. "
                "Устранение: укажите все три поля; в цене должна быть цифра."
            ],
            dry_run=dry_run,
        )
    files = _photo_files(photo_paths, item_code)
    if not dry_run and not files:
        return _result(
            False,
            steps,
            [
                "У объявления нет фотографий. "
                "Устранение: добавьте снимки лота. Объявление без фото не отправляется."
            ],
            dry_run=False,
        )

    secrets = get_secrets()
    psc = (secrets.get("SELLER_PSC") or "").strip()
    if not psc and len(re.sub(r"\D", "", location or "")) >= 4:
        psc = (location or "").strip()
    seller = (secrets.get("SELLER_NAME") or "").strip() or (seller_name or "").strip()
    account_pass = (secrets.get("BAZOS_PASSWORD") or "").strip()
    if not dry_run and not psc:
        errors.append(
            "Почтовый индекс продавца не задан — локация в приложении не заполняется. "
            "Устранение: Настройки → Данные продавца → «Почтовый индекс»."
        )
    if not dry_run and not seller:
        errors.append(
            "Имя продавца не задано. "
            "Устранение: Настройки → Данные продавца → «Имя»."
        )
    if not dry_run and not account_pass:
        errors.append(
            "Пароль Bazoš не задан. "
            "Устранение: Настройки → Bazoš → «Пароль аккаунта»."
        )
    if errors and not dry_run:
        return _result(False, steps, errors, dry_run=False, item_code=item_code)
    cfg = load_config().app.android_bridge.phone_broker
    transport = make_phone_broker_transport(cfg)
    # The broker caps an interactive lease at 600s. A real publish types ~1500
    # characters on the on-screen Gboard plus 8-photo attachment, so the per-char
    # sleeps below are tuned to keep the whole fill+submit inside this window.
    transport.lease_max_duration_s = 600
    evidence = ""
    submitted = False
    final_url = ""
    try:
        transport.begin(broker_platform(platform), "interactive")
        transport.open_app()
        time.sleep(2)
        if not _ensure_portal(transport, platform, steps, errors):
            evidence = _snap(transport, "portal")
            return _result(False, steps, errors, evidence=evidence, dry_run=dry_run, item_code=item_code)
        xml = _open_form(transport, steps, errors)
        if xml is None:
            evidence = _snap(transport, "open-form")
            return _result(False, steps, errors, evidence=evidence, dry_run=dry_run)
        # Pick section + category FIRST: on a fresh form these rows are visible.
        # Attaching photos afterwards pushes them below the fold, where the list
        # pick would scroll past them and report «Select section» missing.
        section_ok = _pick_from_list(transport, "Select section", "sections", label, steps, errors)
        rubric_ok = (
            _pick_from_list(transport, "Select category", "categories", rubric, steps, errors)
            if section_ok
            else False
        )
        if section_ok and rubric_ok:
            form = _read_ui(transport)
            shown = visible_texts(form)
            if label not in shown:
                errors.append(
                    f"После выбора на форме нет раздела «{label}». "
                    "Устранение: повторите сухой прогон; объявление не отправлено."
                )
            if rubric not in shown:
                errors.append(
                    f"После выбора на форме нет рубрики «{rubric}». "
                    "Устранение: повторите сухой прогон; объявление не отправлено."
                )
            else:
                steps.append(f"category on form: {label} / {rubric}")
        # Order keeps every target reachable on a compact form:
        # 1) zip (top), 2) price + contacts (still compact while Description is 1 line),
        # 3) title + 1500-char description, 4) 8 photos (scrolls cleanly up via x=24).
        if psc:
            _pick_zip(transport, psc, steps, errors, platform=platform)
        _fill_price(transport, price=price, steps=steps, errors=errors)
        if seller or account_pass:
            _fill_contact(transport, seller=seller, account_pass=account_pass, steps=steps, errors=errors)
        _fill_public_fields(transport, title=title, description=description, price=price, steps=steps, errors=errors)
        attached = _attach_photos(transport, files, steps, errors) if files else False
        if files and not attached:
            _leave(transport, steps)
            evidence = _snap(transport, "after")
            return _result(False, steps, errors, evidence=evidence, dry_run=dry_run, item_code=item_code)
        if not dry_run and attached and not errors:
            submitted = _tap_submit(transport, steps, errors)
            evidence = _snap(transport, "submitted" if submitted else "submit-failed")
            if submitted:
                final_url = _extract_submitted_url(transport, steps)
                if final_url:
                    steps.append(f"captured live ad url via share: {final_url}")
            # Fallback URL discovery runs via web search after the lease is
            # released if the in-app Share sheet did not expose the link.
        else:
            _leave(transport, steps)
            _clear_draft_title(transport, title, steps, errors)
            evidence = _snap(transport, "after")
    except BrokerMaintenanceError:
        errors.append(
            "Телефон занят окном обслуживания. "
            "Устранение: закройте окно телефона и повторите сухой прогон."
        )
    except AndroidBridgeError as exc:
        log.warning("bazos android publish failed: %s", exc)
        errors.append(
            f"Приложение Bazoš не выполнило публикацию: {exc}. "
            "Объявление не отправлялось."
        )
    finally:
        try:
            _restore_portal(transport, steps, errors)
        except Exception:
            errors.append(
                "Портал Bazoš мог остаться переключённым. "
                "Устранение: откройте App settings → Portal."
            )
        transport.end()

    if submitted and not dry_run and not final_url:
        final_url = _find_published_bazos_url(title, platform=platform)
        if final_url:
            steps.append(f"found live ad url: {final_url}")
        else:
            errors.append(
                "Кнопка отправки в Bazoš нажата, но ссылка на новое объявление не найдена. "
                "Оно не отмечено опубликованным. "
                "Устранение: откройте объявления в приложении и проверьте, нет ли его уже, прежде чем повторять."
            )

    on_home = any(step.startswith("left to home") for step in steps)
    ok = bool(final_url) if not dry_run else (not errors and on_home)
    if errors and on_home and not submitted:
        steps.append("left the form; listing was not submitted")
    hidden = [psc, seller, account_pass]
    steps = [_scrub(step, hidden) for step in steps]
    errors = [_scrub(err, hidden) for err in errors]
    return _result(ok, steps, errors, evidence=evidence, dry_run=dry_run, item_code=item_code, final_url=final_url)


def _photo_files(photo_paths: list[str] | None, item_code: str) -> list[Path]:
    from pathlib import Path as FsPath

    files = [FsPath(path) for path in (photo_paths or []) if path]
    if not files and item_code:
        files = _item_publish_photos(item_code)
    return [path for path in files if path.is_file() and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}][:20]


def _item_publish_photos(item_code: str) -> list[Path]:
    """Publishable files for a lot in exact UI order (first photo is main). No defects."""
    from pathlib import Path as FsPath

    from nextlife.media.pipeline import display_photo_for_chain, logical_photo_chains
    from nextlife.storage.db import get_db_session
    from nextlife.storage.models import Item

    ordered: list[Path] = []
    with get_db_session() as session:
        item = session.get(Item, item_code)
        if item is None:
            return []
        for chain in logical_photo_chains(session, item_code):
            photo = display_photo_for_chain(chain)
            if photo.role == "DEFECT" or not photo.path:
                continue
            ordered.append(FsPath(photo.path))
    return ordered[:8]


# Short gap so the cover's gallery entry is strictly newer than the rest
# (seconds). The system gallery lists media by recency (``Photo taken on``);
# the cover must be the newest to appear first and become the ad's main photo.
_COVER_PUSH_DELAY_S = 2.0


def _stage_exif_free_photos(files: list[Path], stage_dir: Path) -> list[Path]:
    """Return EXIF-free staging copies for any files containing EXIF timestamps.

    Android MediaStore/PhotoPicker sorts by EXIF ``DateTimeOriginal`` before
    upload time, so an older EXIF timestamp (e.g. an unedited ORIGINAL image)
    drops that photo to the bottom of the gallery even if pushed last. Stripping
    EXIF (after baking EXIF orientation into pixels) guarantees all photos sort
    strictly by push order without touching originals on disk.
    """
    from PIL import Image, ImageOps

    staged: list[Path] = []
    for idx, src in enumerate(files):
        try:
            with Image.open(src) as img:
                has_exif = bool(img.getexif()) or bool(img.info.get("exif"))
                if not has_exif:
                    staged.append(src)
                    continue
                oriented = ImageOps.exif_transpose(img)
                if oriented.mode not in ("RGB", "L"):
                    oriented = oriented.convert("RGB")
                out = stage_dir / f"{idx:02d}_{src.stem}.jpg"
                oriented.save(out, format="JPEG", quality=92)
                staged.append(out)
        except Exception:
            staged.append(src)
    return staged


def _safe_mtime(path: Path) -> tuple[float, float] | None:
    """Current (atime, mtime) of a file, or None if it cannot be read."""
    try:
        st = os.stat(path)
        return (st.st_atime, st.st_mtime)
    except OSError:
        return None


def _touch_mtime_now(path: Path) -> None:
    """Bump a file's mtime to now so the gallery treats it as the newest media."""
    try:
        now = time.time()
        os.utime(path, (now, now))
    except OSError:
        pass


def _restore_mtime(path: Path, mtime: tuple[float, float] | None) -> None:
    if mtime is not None:
        try:
            os.utime(path, mtime)
        except OSError:
            pass


def _attach_photos(transport: Any, files: list[Path], steps: list[str], errors: list[str]) -> bool:
    """Push lot photos and pick the new rows in the system gallery. No ADD AD.

    The ad's main photo is the FIRST row the system gallery lists, and the
    gallery is ordered by media recency (``Photo taken on``). Any EXIF
    ``DateTimeOriginal`` is stripped into staging copies first (without modifying
    originals) so old capture dates never sink a cover photo. Then ``rest`` is
    pushed in reverse order, followed after ``_COVER_PUSH_DELAY_S`` by the cover
    alone so the cover appears first (top-left) and becomes the ad's main photo.
    """
    raw_cover = files[0]
    original_mtime = _safe_mtime(raw_cover)
    with tempfile.TemporaryDirectory(prefix="bazos_photos_") as tmp_dir:
        staged = _stage_exif_free_photos(files, Path(tmp_dir))
        cover, rest = staged[0], list(reversed(staged[1:]))
        try:
            if rest:
                transport.push_media(rest)
                _touch_mtime_now(raw_cover)
                time.sleep(_COVER_PUSH_DELAY_S)
            transport.push_media([cover])
        except AndroidBridgeError as exc:
            log.warning("bazos photo push failed: %s", exc)
            errors.append(
                "Фотографии лота не загрузились на телефон. "
                "Устранение: объявление без фото не отправляется."
            )
            return False
        finally:
            _restore_mtime(raw_cover, original_mtime)
    steps.append(f"photos pushed: {len(files)}")
    tiles = _open_gallery(transport, steps, errors)
    if tiles is None:
        return False
    tapped: list[Box] = []
    seen: list[tuple[tuple[str, Box], ...]] = []
    for _ in range(5):
        xml = _read_ui(transport)
        tiles = photo_tiles(xml)
        for _desc, box in tiles:
            if len(tapped) >= len(files):
                break
            if box not in tapped:
                _tap_box(transport, box)
                tapped.append(box)
                time.sleep(0.4)
        if len(tapped) >= len(files):
            break
        signature = tuple(tiles)
        if signature in seen:
            break
        seen.append(signature)
        transport.scroll_down()
        time.sleep(0.8)
    if len(tapped) < len(files):
        errors.append(
            "Загруженные фото не появились отдельными снимками в галерее. "
            "Устранение: объявление без фото не отправляется."
        )
        _back_to_form(transport)
        return False
    if not _confirm_photos(transport, steps, errors, expected_count=len(files)):
        _back_to_form(transport)
        return False
    steps.append(f"photos attached: {len(files)}")
    return True


def _tap_add_photos(transport: Any) -> bool:
    """Find and tap 'Add photos' on the form. If scrolled down, scroll toward top."""
    for _ in range(5):
        xml = _read_ui(transport)
        for node in _nodes(xml):
            if (node.get("text") == "Add photos" or node.get("desc") == "Add photos") and node.get("bounds"):
                _tap_box(transport, node["bounds"])
                return True
        _scroll_toward_top(transport)
    return False


def _open_gallery(transport: Any, steps: list[str], errors: list[str]) -> list[tuple[str, Box]] | None:
    """Open Choose from gallery and return the rows already on screen."""
    if screen_kind(_read_ui(transport)) != "form" and not _open_form(transport, steps, errors):
        return None
    if not _tap_add_photos(transport):
        errors.append(
            "На форме нет «Add photos». "
            "Устранение: объявление без фото не отправляется."
        )
        return None
    xml = ""
    for _ in range(6):
        time.sleep(0.5)
        xml = _read_ui(transport)
        if screen_kind(xml) == "photos":
            break
    if screen_kind(xml) != "photos" or not _tap_photo_add(transport, xml):
        errors.append(
            "Экран снимков Bazoš не открылся. "
            "Устранение: объявление без фото не отправляется."
        )
        return None
    time.sleep(0.8)
    xml = _read_ui(transport)
    if "permission_allow_all_button" in xml or "permission_allow_button" in xml:
        selector = (
            "resource-id=com.android.permissioncontroller:id/permission_allow_all_button"
            if "permission_allow_all_button" in xml
            else "resource-id=com.android.permissioncontroller:id/permission_allow_button"
        )
        transport._tap_selector(selector)
        time.sleep(1.0)
        xml = _read_ui(transport)
    for _ in range(6):
        if screen_kind(xml) == "photo_sheet":
            break
        time.sleep(0.5)
        xml = _read_ui(transport)
    if screen_kind(xml) != "photo_sheet":
        errors.append(
            "Пункт «Choose from gallery» не открылся. "
            "Устранение: объявление без фото не отправляется."
        )
        return None
    gal_node = next(
        (
            n
            for n in _nodes(xml)
            if (n.get("text") == "Choose from gallery" or n.get("desc") == "Choose from gallery")
            and n.get("bounds")
        ),
        None,
    )
    if gal_node:
        _tap_box(transport, gal_node["bounds"])
    elif not _tap_text(transport, "Choose from gallery"):
        errors.append(
            "Пункт «Choose from gallery» не открылся. "
            "Устранение: объявление без фото не отправляется."
        )
        return None
    for _ in range(8):
        time.sleep(0.5)
        xml = _read_ui(transport)
        if screen_kind(xml) == "gallery":
            break
    if screen_kind(xml) != "gallery":
        shown = ", ".join(_redact(item) for item in visible_texts(xml)[:12]) or "пусто"
        errors.append(
            f"Галерея телефона не открылась ({shown}). "
            "Устранение: объявление без фото не отправляется."
        )
        return None

    # Expand drag handle if PhotoPicker opened as a half-screen sheet
    drag_node = next(
        (n for n in _nodes(xml) if (n.get("desc") == "Drag handle" or "drag_handle" in n.get("resource_id", "")) and n.get("bounds")),
        None,
    )
    if drag_node and drag_node.get("bounds"):
        bx = drag_node["bounds"]
        cx, cy = (bx[0] + bx[2]) // 2, (bx[1] + bx[3]) // 2
        try:
            transport._op("swipe", {"x1": cx, "y1": cy, "x2": cx, "y2": 100, "duration_ms": 300})
            time.sleep(1.2)
            xml = _read_ui(transport)
        except Exception:
            pass

    return photo_tiles(xml)


def _confirm_photos(transport: Any, steps: list[str], errors: list[str], expected_count: int = 0) -> bool:
    """Leave via the picker Done, then the in-app DONE when the counter is not 0/20."""
    for _ in range(6):
        xml = _read_ui(transport)
        kind = screen_kind(xml)
        if kind == "form":
            return True
        if kind == "photos":
            counter = next((item for item in visible_texts(xml) if re.fullmatch(r"\d+/20", item)), "")
            if counter and not counter.startswith("0/"):
                if expected_count and counter != f"{expected_count}/20":
                    log.warning("Attached photos counter mismatch: got %s, expected %d/20", counter, expected_count)
                done_node = next(
                    (
                        n
                        for n in _nodes(xml)
                        if (n.get("text") in ("DONE", "Done", "HOTOVO", "Hotovo") or n.get("desc") in ("DONE", "Done", "HOTOVO", "Hotovo")) and n.get("bounds")
                    ),
                    None,
                )
                if done_node and done_node.get("bounds"):
                    _tap_box(transport, done_node["bounds"])
                    time.sleep(1.5)
                    continue
                if any(_tap_text(transport, lbl) for lbl in ("DONE", "Done", "HOTOVO", "Hotovo")):
                    time.sleep(1.5)
                    continue
                return True
            errors.append(
                "Снимки не попали в объявление (счётчик 0/20). "
                "Устранение: объявление без фото не отправляется."
            )
            return False
        confirm = gallery_confirm_label(xml)
        if confirm:
            node = next(
                (
                    n
                    for n in _nodes(xml)
                    if (n.get("text") == confirm or n.get("desc") == confirm) and n.get("bounds")
                ),
                None,
            )
            if node and node.get("bounds"):
                _tap_box(transport, node["bounds"])
                steps.append(f"photo confirm: {confirm}")
                time.sleep(1.5)
                continue
            if _tap_text(transport, confirm):
                steps.append(f"photo confirm: {confirm}")
                time.sleep(1.5)
                continue
        shown = ", ".join(_redact(item) for item in visible_texts(xml)[:12]) or "пусто"
        errors.append(
            f"После выбора фото экран не подтверждён ({shown}). "
            "Устранение: объявление без фото не отправляется."
        )
        return False
    errors.append(
        "Экран фотографий не закрылся. "
        "Устранение: объявление без фото не отправляется."
    )
    return False


def _tap_photo_add(transport: Any, xml: str) -> bool:
    """The dashed Add tile. Never the bottom-nav Add label."""
    label = next(
        (
            node["bounds"]
            for node in _nodes(xml)
            if node["text"] == "Add" and node["bounds"] and node["bounds"][1] < 1800
        ),
        None,
    )
    if label is None:
        return False
    px, py = _center(label)
    target = label
    target_area = (label[2] - label[0]) * (label[3] - label[1])
    for node in _nodes(xml):
        box = node["bounds"]
        if not node.get("click") or not box or box[1] >= 1800:
            continue
        if box[0] <= px <= box[2] and box[1] <= py <= box[3]:
            area = (box[2] - box[0]) * (box[3] - box[1])
            if area < target_area:
                target = box
                target_area = area
    _tap_box(transport, target)
    return True


def _back_to_form(transport: Any) -> None:
    for _ in range(5):
        if screen_kind(_read_ui(transport)) == "form":
            return
        _key_back(transport)
        time.sleep(0.6)


def _tap_submit(transport: Any, steps: list[str], errors: list[str]) -> bool:
    """Tap ADD AD button at the bottom of the form."""
    for _ in range(6):
        xml = _read_ui(transport)
        texts = visible_texts(xml)
        if "ADD AD" in texts or any("ADD AD" in (n.get("text") or "").upper() for n in _nodes(xml)):
            break
        _form_scroll_down(transport)
    if not _tap_visible(transport, "ADD AD"):
        errors.append(
            "На форме нет кнопки ADD AD. "
            "Устранение: объявление не отправлено."
        )
        return False
    # The app settles through intermediate frames before the success screen
    # ("Done, your ad will be active in 10 minutes"). Poll until it stabilizes;
    # if a "overwrite profile data" confirm frame appears, tap ADD AD once more
    # to actually publish.
    confirmed = False
    shown: list[str] = []
    xml = ""
    for _ in range(9):
        time.sleep(2.0)
        xml = _read_ui(transport)
        shown = [_redact(item) for item in visible_texts(xml)[:20]]
        blob = " ".join(shown).lower()
        outcome = submit_outcome(xml)
        kind = screen_kind(xml)
        if outcome == "published" or (outcome != "form_open" and (kind in ("home", "scam") or "inzer\u00e1t" in blob)):
            steps.append("ad submitted successfully")
            return True
        if outcome == "confirm_overwrite" and not confirmed:
            steps.append("confirming contact-data overwrite")
            _tap_visible(transport, "ADD AD")
            confirmed = True
            continue
        if outcome == "sms_verification":
            steps.append("after ADD AD: " + " | ".join(shown))
            steps.append("SMS verification requested by Bazo\u0161 app")
            errors.append(
                "Bazo\u0161 запросил код из SMS для подтверждения номера телефона. "
                "Устранение: откройте SMS на телефоне, введите код в приложении Bazo\u0161 и повторите публикацию."
            )
            return False
        if outcome == "form_open":
            detail = next(
                (item for item in shown if any(m in item.lower() for m in (
                    "can't", "cannot", "empty", "chyba", "vyplňte", "required", "has to be", "must be"
                ))),
                "",
            )
            if detail:
                steps.append("after ADD AD: " + " | ".join(shown))
                errors.append(
                    "Форма осталась открытой после ADD AD. Объявление не создано."
                    f" На форме: «{detail}». Устранение: исправьте текст ошибки на форме и повторите."
                )
                return False
            continue
        if confirmed:
            break
    steps.append("after ADD AD: " + " | ".join(shown))
    steps.append("submit screen unrecognized")
    errors.append(
        "Кнопка отправки в Bazo\u0161 нажата, но подтверждение публикации не получено. "
        "Объявление не отмечено опубликованным. Устранение: откройте объявления в приложении и проверьте, нет ли его уже, прежде чем повторять."
    )
    return False


def _voice_marker_visible(xml: str) -> bool:
    """True when the description row's mic («Start voice recording») is on-screen.

    That mic is the only reliable anchor for the Ad-title/Description region —
    field_roles keys the description field on it and the title is the field above.
    When the form is scrolled to the bottom (the contact section) the mic is
    off-screen, and field_roles then falls back to the topmost EditTexts, which
    are the phone/name/password rows — the mixup that landed the title in the
    password field. So we scroll up until this marker is visible first.
    """
    for node in _nodes(xml):
        if not node["bounds"]:
            continue
        if "Start voice recording" in ((node.get("text") or "") + (node.get("desc") or "")):
            return True
    return False


def _edittexts_contain(xml: str, prefix: str) -> bool:
    """True when any visible EditText carries the given text prefix."""
    if not prefix:
        return True
    for node in _nodes(xml):
        if node["cls"] == "EditText" and prefix in (node.get("text") or ""):
            return True
    return False


def _max_edittext_len(xml: str) -> int:
    """Longest visible EditText text — a proxy for the filled description."""
    return max(
        (len(node.get("text") or "") for node in _nodes(xml) if node["cls"] == "EditText"),
        default=0,
    )


def _form_has_text(transport: Any, prefix: str, max_scrolls: int = 5) -> bool:
    """Scroll toward the top while looking for ``prefix`` in any EditText."""
    for _ in range(max_scrolls):
        if _edittexts_contain(_read_ui(transport), prefix):
            return True
        _scroll_toward_top(transport)
    return _edittexts_contain(_read_ui(transport), prefix)


def _fill_public_fields(
    transport: Any,
    *,
    title: str,
    description: str,
    price: str,
    steps: list[str],
    errors: list[str],
) -> None:
    # This runs last (after photos/zip/contact), so the form is scrolled to the
    # bottom. Scroll up until the description's voice marker is on-screen — only
    # there is field_roles reliable — then type. The scroll/focus race can drop a
    # field's text, so every type is verified against the UI and retried.
    for _ in range(14):
        if _voice_marker_visible(_read_ui(transport)):
            break
        _scroll_toward_top(transport)

    # --- Ad title: type, verify the text actually landed, retry by re-locating.
    title_prefix = (title or "")[:10]
    title_ok = False
    for _attempt in range(3):
        roles = field_roles(_read_ui(transport))
        if "title" not in roles:
            _scroll_toward_top(transport)
            continue
        _type_unicode(transport, roles["title"]["bounds"], title)
        time.sleep(0.6)
        if _form_has_text(transport, title_prefix):
            title_ok = True
            break
    if not title_ok:
        errors.append(
            "Заголовок не ввёлся в поле Ad title. "
            "Устранение: повторите прогон; объявление не отправлено."
        )
        return

    # --- Description: re-locate it (the title type can auto-scroll), type it in
    # fast mode (1500+ chars must fit the lease), then verify a long field filled.
    roles = {}
    for _ in range(6):
        roles = field_roles(_read_ui(transport))
        if "description" in roles:
            break
        _scroll_toward_top(transport)
    if "description" not in roles:
        errors.append(
            "Поле описания не найдено после заполнения заголовка. "
            "Устранение: повторите прогон; объявление не отправлено."
        )
        return
    desc_ok = False
    for _attempt in range(2):
        _type_unicode(transport, roles["description"]["bounds"], description)
        time.sleep(0.8)
        # A fully-typed description is a long EditText; the title maxes at 40
        # chars, so >= 50 means the description field actually filled (retry a
        # partial/empty one, never double-type a complete one).
        if _max_edittext_len(_read_ui(transport)) >= 50:
            desc_ok = True
            break
        roles = field_roles(_read_ui(transport))
        if "description" not in roles:
            break
    if not desc_ok:
        errors.append(
            "Описание не ввёлось в поле Description (текст не прочитан). "
            "Устранение: повторите прогон; объявление не отправлено."
        )
        return
    steps.append("filled title, description (verified)")


def _fill_price(
    transport: Any,
    *,
    price: str,
    steps: list[str],
    errors: list[str],
) -> None:
    # The price on the add-ad form is a collapsed expander at the bottom (a tiny
    # EditText). Tap it to expand the 'Price' section before filling. Run this on
    # the fresh form, before the photo tiles push the field below the map.
    _scroll_toward_top(transport)
    xml = _read_ui(transport)
    if not any(q in visible_texts(xml) for q in ("Price", "Cena", "Choose another option")):
        edits = sorted(
            (n for n in _nodes(xml) if n["cls"] == "EditText" and n["bounds"]),
            key=lambda n: n["bounds"][1],
        )
        if edits:
            cx, cy = _center(edits[-1]["bounds"])
            transport._op("tap", {"x": cx, "y": cy})
            time.sleep(1.6)
    for _ in range(6):
        xml = _read_ui(transport)
        if any(q in visible_texts(xml) for q in ("Choose another option", "Vyberte jinou možnost", "Price", "Cena")):
            break
        _form_scroll_down(transport)
    xml = _read_ui(transport)
    nodes = _nodes(xml)
    price_edit = None
    price_lbl = next((n for n in nodes if n.get("text") in ("Price", "Cena") and n.get("bounds")), None)
    if price_lbl:
        if price_lbl.get("cls") == "EditText":
            price_edit = price_lbl
        else:
            cands = [
                n for n in nodes
                if n.get("cls") == "EditText" and n.get("bounds")
                and n["bounds"][1] >= price_lbl["bounds"][3] - 10 and n["bounds"][1] <= price_lbl["bounds"][3] + 140
            ]
            if cands:
                price_edit = cands[0]
    if not price_edit:
        choose = next((n for n in nodes if n["text"] in ("Choose another option", "Vyberte jinou možnost") and n["bounds"]), None)
        if choose:
            above = [n for n in nodes if n.get("cls") == "EditText" and n.get("bounds") and n["bounds"][3] <= choose["bounds"][1] + 10]
            if above:
                price_edit = max(above, key=lambda n: n["bounds"][3])
    if price_edit:
        try:
            price_czk = str(int(round(float(price.strip().replace(",", ".")))))
        except ValueError:
            price_czk = price.strip()
        _type_into(transport, price_edit["bounds"], price_czk)
        time.sleep(0.6)
        if not _edittexts_contain(_read_ui(transport), price_czk):
            _tap_box(transport, price_edit["bounds"])
            time.sleep(0.4)
            for ch in price_czk:
                if ch.isdigit():
                    transport._op("keyevent", {"keycode": 7 + int(ch)})
                    time.sleep(0.08)
            time.sleep(0.5)
        steps.append(f"filled price ({price_czk})")
    else:
        errors.append(
            "Поле цены не найдено на форме. "
            "Устранение: форма приложения изменилась; объявление не отправлено."
        )


def _pick_zip(
    transport: Any,
    psc: str,
    steps: list[str],
    errors: list[str],
    *,
    platform: str = "bazos_cz",
) -> None:
    for _ in range(4):
        xml = _read_ui(transport)
        shown_blob = " ".join(visible_texts(xml))
        if any(q in shown_blob for q in ("Praha 414", "Praha 4", "148 00", "14800", "Česká republika", "Slovensko")):
            steps.append("zip: location already pre-filled on form")
            return
        if "Location (ZIP)" in shown_blob:
            break
        _scroll_toward_top(transport)
        time.sleep(0.4)

    xml = _read_ui(transport)
    shown_blob = " ".join(visible_texts(xml))
    if any(q in shown_blob for q in ("Praha 414", "Praha 4", "148 00", "14800", "Česká republika", "Slovensko")):
        steps.append("zip: location already pre-filled on form")
        return

    if not _tap_visible(transport, "Location (ZIP)"):
        if any(q in shown_blob for q in ("Praha", "14800", "148 00", "Česká republika", "Slovensko")):
            steps.append("zip: location already pre-filled on form")
            return
        errors.append(
            "На форме нет строки локации. "
            "Устранение: прокрутите форму к «Location (ZIP)»; геолокация не включается."
        )
        return
    time.sleep(1.2)
    xml = _read_ui(transport)
    if screen_kind(xml) == "location_permission":
        try:
            transport._tap_selector("resource-id=com.android.permissioncontroller:id/permission_deny_button")
        except Exception:
            pass
        time.sleep(1.0)
        xml = _read_ui(transport)
    if screen_kind(xml) != "zip":
        errors.append(
            "Поиск локации не открылся. "
            "Устранение: повторите сухой прогон. Текущая геолокация не используется."
        )
        _back_to_form(transport)
        return
    edits = [node for node in _nodes(xml) if node["cls"] == "EditText" and node["bounds"]]
    if not edits:
        errors.append(
            "В поиске локации нет поля ввода. "
            "Устранение: повторите сухой прогон; объявление не отправляется."
        )
        _key_back(transport)
        return
    chosen = False
    for query in _zip_queries(psc, platform=platform):
        xml = _read_ui(transport)
        edits = [node for node in _nodes(xml) if node["cls"] == "EditText" and node["bounds"]]
        if not edits:
            break
        _type_into(transport, edits[0]["bounds"], query)
        time.sleep(2.2)
        xml = _read_ui(transport)
        if _zip_miss(xml):
            continue
        box = _zip_choice(xml, psc, platform=platform)
        if box is None:
            continue
        _tap_box(transport, box)
        time.sleep(1.2)
        if screen_kind(_read_ui(transport)) == "zip":
            continue
        steps.append("zip: selected a place row")
        chosen = True
        break
    if chosen:
        return
    errors.append(
        "Индекс из настроек не найден в поиске локации. "
        "Устранение: проверьте «Почтовый индекс» в данных продавца. "
        "Текущая геолокация не используется, объявление не отправляется."
    )
    _key_back(transport)


def _pick_from_list(
    transport: Any,
    entry: str,
    kind: str,
    label: str,
    steps: list[str],
    errors: list[str],
) -> bool:
    if not _tap_visible(transport, entry):
        errors.append(
            f"На форме нет пункта «{entry}». "
            "Устранение: откройте форму добавления объявления заново."
        )
        return False
    xml = ""
    for _ in range(6):
        time.sleep(0.5)
        xml = _read_ui(transport)
        if screen_kind(xml) == kind:
            break
    else:
        errors.append(
            f"Список «{entry}» не открылся. "
            "Устранение: объявление не отправляется, экран не угадывается."
        )
        return False
    seen: list[str] = []
    # The list header («Categories» / «All categories») scrolls off the top.
    # A later dump then has only rubric rows and is not a new screen.
    for _ in range(8):
        xml = _read_ui(transport)
        kind_now = screen_kind(xml)
        box = _visible_label_box(xml, label)
        if box is not None:
            _tap_box(transport, box)
            steps.append(f"tapped {kind}: {label}")
            for _ in range(6):
                time.sleep(0.5)
                if screen_kind(_read_ui(transport)) == "form":
                    return True
            errors.append(
                f"После пункта «{label}» форма не вернулась. "
                "Устранение: объявление не отправляется."
            )
            return False
        if kind_now in {"form", "home", "zip", "photos", "photo_sheet", "gallery", "scam"}:
            shown = ", ".join(_redact(item) for item in visible_texts(xml)[:12]) or "пусто"
            errors.append(
                f"Список «{label}» закрылся ({kind_now}: {shown}). "
                "Устранение: объявление не отправляется, экран не угадывается."
            )
            return False
        signature = "|".join(visible_texts(xml))
        if signature in seen:
            break
        seen.append(signature)
        transport.scroll_down()
    errors.append(
        f"Пункт «{label}» не появился в списке. "
        "Устранение: проверьте путь категории; объявление не отправляется."
    )
    _key_back(transport)
    return False


def _fill_contact(
    transport: Any,
    *,
    seller: str,
    account_pass: str,
    steps: list[str],
    errors: list[str],
) -> None:
    """Name and password sit under the Phone row. Email is left empty.

    The overwrite-profile checkbox is never tapped. Values are not logged.
    """
    xml = ""
    for _ in range(6):
        xml = _read_ui(transport)
        if "Overwrite my user profile data" in " ".join(visible_texts(xml)):
            break
        _form_scroll_down(transport)
    else:
        errors.append(
            "Блок контактов (имя и пароль) не найден на форме. "
            "Устранение: прокрутите форму до «Ad details»; объявление не отправляется."
        )
        return
    edits = [node for node in _nodes(xml) if node["cls"] == "EditText" and node["bounds"]]
    phone = next((edit for edit in edits if len(re.sub(r"\D", "", edit["text"])) >= 8), None)
    if phone is None:
        errors.append(
            "Телефон в профиле приложения пуст. "
            "Устранение: откройте профиль Bazoš на телефоне; номер из чата не подставляется."
        )
        return
    below = [edit for edit in edits if edit["bounds"][1] > phone["bounds"][3] - 8]
    below.sort(key=lambda edit: edit["bounds"][1])
    # Order under the phone row, confirmed on the 2.26.1 form: name, e-mail, password.
    if len(below) < 3:
        errors.append(
            "Под телефоном нет трёх полей (имя, почта, пароль). "
            "Устранение: форма приложения изменилась; объявление не отправляется."
        )
        return
    if seller:
        _type_into(transport, below[0]["bounds"], seller)
        steps.append("name: set")
    if account_pass:
        _type_into(transport, below[2]["bounds"], account_pass)
        steps.append("password: set")
    steps.append("email left empty; profile overwrite not checked")


def _open_form(transport: Any, steps: list[str], errors: list[str]) -> str | None:
    for _ in range(12):
        xml = _read_ui(transport)
        leaving = discard_label(xml)
        if leaving:
            _tap_text(transport, leaving)
            steps.append("discarded unsaved changes")
            time.sleep(1.0)
            continue
        kind = screen_kind(xml)
        if kind == "form":
            steps.append("form open")
            return xml
        if kind == "notification":
            transport._tap_selector(
                "resource-id=com.android.permissioncontroller:id/permission_deny_and_dont_ask_again_button"
            )
        elif kind == "location_permission":
            transport._tap_selector(
                "resource-id=com.android.permissioncontroller:id/permission_deny_button"
            )
        elif kind == "scam":
            shown = visible_texts(xml)
            target = "CONTINUE" if "CONTINUE" in shown else "UNDERSTOOD"
            transport._tap_selector(f"text={target}")
        elif kind == "home":
            transport._tap_selector("resource-id=cz.ackee.bazos:id/bottom_nav_new_ad")
        elif kind in {"photos", "photo_sheet", "gallery", "zip", "sections", "categories"}:
            _key_back(transport)
        else:
            shown = ", ".join(_redact(item) for item in visible_texts(xml)[:12]) or "пусто"
            errors.append(
                f"Неизвестный экран приложения Bazoš ({shown}). "
                "Устранение: объявление не отправляется. Повторите после закрытия лишних окон."
            )
            return None
        time.sleep(1.2)
    errors.append(
        "Форма объявления не открылась. "
        "Устранение: откройте Bazoš на телефоне вручную и повторите сухой прогон."
    )
    return None


def _leave(transport: Any, steps: list[str]) -> None:
    for _ in range(6):
        xml = _read_ui(transport)
        kind = screen_kind(xml)
        if kind == "home":
            steps.append("left to home")
            return
        label = discard_label(xml)
        if label and kind not in {"form", "home"}:
            _tap_text(transport, label)
            steps.append("discarded unsaved changes")
            time.sleep(1.0)
            continue
        if kind == "photo_sheet" and _tap_text(transport, "CANCEL"):
            time.sleep(0.8)
            continue
        _key_back(transport)
        time.sleep(0.8)
    steps.append("leave: home screen not reached")


def _clear_draft_title(transport: Any, title: str, steps: list[str], errors: list[str]) -> None:
    """If backing out kept a draft, wipe the title we just typed. No submit."""
    xml = _open_form(transport, steps, errors)
    if not xml:
        return
    roles = field_roles(xml)
    title_node = roles.get("title")
    if title_node and title and title in (title_node["text"] or ""):
        _type_into(transport, title_node["bounds"], "")
        for key in ("description", "price"):
            node = roles.get(key)
            if node:
                _type_into(transport, node["bounds"], "")
        steps.append("cleared draft text")
    else:
        steps.append("draft title not kept")
    _leave(transport, steps)


def _zip_queries(psc: str, *, platform: str = "bazos_cz") -> list[str]:
    """Same saved code, with and without the Czech space, plus CZ fallback for SK."""
    raw = (psc or "").strip()
    digits = re.sub(r"\D", "", raw)
    queries: list[str] = []
    for candidate in (raw, digits, f"{digits[:3]} {digits[3:]}" if len(digits) == 5 else ""):
        if candidate and candidate not in queries:
            queries.append(candidate)
    if platform == "bazos_sk":
        for cz_fb in ("Česká republika", "11000"):
            if cz_fb not in queries:
                queries.append(cz_fb)
    return queries


def _zip_miss(xml: str) -> bool:
    blob = " ".join(visible_texts(xml)).lower()
    return "did not match any results" in blob or "you have not searched for anything yet" in blob


def _zip_choice(xml: str, psc: str, *, platform: str = "bazos_cz") -> Box | None:
    """A place row that contains the postal code. The query field is not a row."""
    digits = re.sub(r"\D", "", psc)
    if len(digits) < 4:
        return None
    allowed_digits = {digits}
    if platform == "bazos_sk":
        allowed_digits.add("11000")
    matches: list[Box] = []
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return None
    for node in root.iter("node"):
        if (node.get("class") or "").endswith("EditText"):
            continue
        blob = f"{node.get('text') or ''} {node.get('content-desc') or ''}".strip()
        low = blob.lower()
        if (
            not blob
            or "use current location" in low
            or "did not match" in low
            or "search location" in low
            or "you have not searched" in low
        ):
            continue
        row_digits = re.sub(r"\D", "", blob)
        if not any(d in row_digits for d in allowed_digits):
            continue
        letters = re.sub(r"\d", "", re.sub(r"[^\w]", "", blob, flags=re.UNICODE))
        if len(letters) < 2:
            continue
        box = _bounds(node.get("bounds") or "")
        if box and box[3] - box[1] > 20 and box[1] > 260:
            matches.append(box)
    if not matches:
        return None
    matches.sort(key=lambda box: (box[2] - box[0]) * (box[3] - box[1]))
    return matches[0]


def _visible_label_box(xml: str, label: str) -> Box | None:
    needle = _fold(label)
    for node in _nodes(xml):
        if not node["text"] or _fold(node["text"]) != needle or not node["bounds"]:
            continue
        box: Box = node["bounds"]
        height = box[3] - box[1]
        if box[1] > 250 and box[3] < 2200 and height > 30:
            return box
    return None


def _tap_visible(transport: Any, text: str) -> bool:
    for _ in range(3):
        if text in visible_texts(_read_ui(transport)) and _tap_text(transport, text):
            return True
        _scroll_toward_top(transport)
    for _ in range(3):
        if text in visible_texts(_read_ui(transport)) and _tap_text(transport, text):
            return True
        transport.scroll_down()
    return False


# The phone's active IME is Gboard, not ADBKeyBoard — so the broker `text`
# (ADB_INPUT_B64) and `clear_text` (ADB_CLEAR_TEXT) broadcasts never land and
# typed text is silently dropped (verified: keyevent works, `text` does not).
#
# Letters are typed by TAPPING the on-screen Gboard key (raw keyevents for
# letters are unreliable for case: a sticky shift does not carry across
# separate `input keyevent` calls). Case is controlled by the persistent
# caps-lock, which a DOUBLE-TAP of the shift key toggles on/off; a single tap,
# a long-press, or a shift keyevent all failed to produce a clean uppercase.
# The very FIRST character of a field is tapped without touching the shift key,
# so the field's own sentence-autocapitalisation decides it — this is exactly
# how the real account password (which starts lowercase) is confirmed to land
# byte-for-byte. Digits and `#`/`*`/space have no key on the Gboard letter row,
# so they go through keyevent instead. Diacritics are transliterated to ASCII
# (still fully readable Czech). Coordinates below are tap-validated on the
# 1080x2400 device.
_GB_SHIFT: tuple[int, int] = (84, 2047)
_GB_KEYS: dict[str, tuple[int, int]] = {
    "q": (62, 1800), "w": (169, 1800), "e": (276, 1800), "r": (382, 1800), "t": (489, 1800),
    "y": (596, 1800), "u": (703, 1800), "i": (806, 1800), "o": (913, 1800), "p": (1016, 1800),
    "a": (107, 1920), "s": (216, 1920), "d": (325, 1920), "f": (434, 1920), "g": (543, 1920),
    "h": (652, 1920), "j": (761, 1920), "k": (870, 1920), "l": (979, 1920),
    "z": (216, 2036), "x": (325, 2036), "c": (432, 2036), "v": (540, 2036), "b": (648, 2036),
    "n": (756, 2036), "m": (864, 2036),
}
_GB_KEYEVENT: dict[str, int] = {
    "0": 7, "1": 8, "2": 9, "3": 10, "4": 11,
    "5": 12, "6": 13, "7": 14, "8": 15, "9": 16,
    "#": 18, "*": 17,
    " ": 62, ",": 55, ".": 56, "-": 69, "/": 76,
    "\n": 66, "(": 47, ")": 50,
}
# Czech diacritics have no on-screen key, so the ad text is sent without them
# (transliterated to ASCII — still fully readable Czech); case is preserved.
_TRANSLIT: dict[str, str] = {
    "á": "a", "č": "c", "ď": "d", "ě": "e", "ň": "n", "ř": "r", "š": "s",
    "ť": "t", "ů": "u", "ý": "y", "ž": "z",
    "Á": "A", "Č": "C", "Ď": "D", "Ě": "E", "Ň": "N", "Ř": "R", "Š": "S",
    "Ť": "T", "Ů": "U", "Ý": "Y", "Ž": "Z",
}


def _gb_caps_lock(transport: Any) -> None:
    """Toggle the persistent Gboard caps-lock (double-tap the shift key)."""
    transport._op("tap", {"x": _GB_SHIFT[0], "y": _GB_SHIFT[1]})
    time.sleep(0.10)
    transport._op("tap", {"x": _GB_SHIFT[0], "y": _GB_SHIFT[1]})
    time.sleep(0.22)


def _type_keyevent(transport: Any, box: Box, value: str, *, fast: bool = False) -> None:
    """Type ``value`` into the field at ``box`` on the active Gboard.

    Taps the field, then types each character: letters by tapping the on-screen
    key (case via the double-tap caps-lock), digits and ``#``/``*``/space by
    keyevent. Case is explicit for every character — including the first — so the
    result does not depend on the field's sentence-autocapitalisation (the
    Ad-title field autocaps, the Description field does not). Text is
    transliterated and internal whitespace collapsed, but case is preserved (the
    account password depends on it) and leading/trailing characters are not
    stripped.

    ``fast=True`` tightens the inter-key sleeps for long free-text fields (a full
    1500+ character description must type inside the 600s lease). The critical,
    short password and the title keep the slower, drop-resistant default."""
    letter_sleep = 0.05 if fast else 0.10
    key_sleep = 0.05 if fast else 0.09
    _tap_box(transport, box)
    time.sleep(0.4 if fast else 0.5)
    text = "".join(_TRANSLIT.get(ch, ch) for ch in (value or ""))
    text = re.sub(r"[ \t]+", " ", text)
    caps = False  # caps-lock is off on a freshly focused field
    for ch in text:
        lc = ch.lower()
        if lc in _GB_KEYS:
            want = ch != lc
            if want != caps:
                _gb_caps_lock(transport)
                caps = want
            x, y = _GB_KEYS[lc]
            transport._op("tap", {"x": x, "y": y})
            time.sleep(letter_sleep)
        elif ch in _GB_KEYEVENT:
            transport._op("keyevent", {"keycode": _GB_KEYEVENT[ch]})
            # A newline (Enter) needs a longer settle so the multi-line field
            # commits the line break before the next character is typed.
            time.sleep(0.20 if ch == "\n" else key_sleep)
    if caps:
        _gb_caps_lock(transport)  # reset caps-lock off for the next field


def _type_into(transport: Any, box: Box, value: str, *, fast: bool = False) -> None:
    """Focus ``box``, clear previous text if any, and type ``value`` via ADBKeyBoard."""
    _tap_box(transport, box)
    time.sleep(0.4)
    try:
        transport._op("clear_text", {})
        time.sleep(0.2)
    except Exception:
        pass
    if value:
        transport._text(value)


def _type_unicode(transport: Any, box: Box, value: str) -> None:
    """Focus ``box``, clear prior text if any, and type ``value`` verbatim via ADBKeyBoard."""
    _tap_box(transport, box)
    time.sleep(0.5)
    try:
        transport._op("clear_text", {})
        time.sleep(0.2)
    except Exception:
        pass
    transport._text(value)


def _tap_text(transport: Any, text: str) -> bool:
    try:
        transport._tap_selector(f"text={text}")
    except AndroidBridgeError:
        return False
    return True


def _tap_box(transport: Any, box: Box) -> None:
    x, y = _center(box)
    transport._op("tap", {"x": x, "y": y})


def _key_back(transport: Any) -> None:
    transport._op("keyevent", {"keycode": 4})


def _scroll_toward_top(transport: Any) -> None:
    # Swipe along the outer margin (x=24 < map left edge 44) so the Google Map never steals the drag.
    transport._op("swipe", {"x1": 24, "y1": 500, "x2": 24, "y2": 1800, "duration_ms": 400})
    time.sleep(1.0)


def _form_scroll_down(transport: Any) -> str:
    """Scroll the add-ad form down and return the new UI XML.

    The transport default (swipe y1500→500) starts on the bottom nav
    (Ads/Favourite/Add/Agent/Profile, y~1387) and does not move the form, and a
    swipe starting on the Google Map pans the map instead. Start the gesture on
    the form content just below the map; if that does not move the screen, fall
    back to a higher start point."""
    xml = _read_ui(transport)
    for y1, y2 in ((1250, 450), (1100, 400)):
        before = " ".join(visible_texts(xml))
        transport._op("swipe", {"x1": 540, "y1": y1, "x2": 540, "y2": y2, "duration_ms": 450})
        time.sleep(0.9)
        xml = _read_ui(transport)
        if " ".join(visible_texts(xml)) != before:
            return xml
    return xml


def _read_ui(transport: Any) -> str:
    transport._wake()
    return str(transport._op("ui_dump").get("xml") or "")


def _snap(transport: Any, name: str) -> str:
    folder = get_data_dir() / "evidence" / "bazos-android"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"{name}-{datetime.now(UTC).strftime('%H%M%S')}.png"
        transport.screenshot(dest)
        return str(dest)
    except Exception:
        log.exception("bazos android evidence screenshot failed")
        return ""


def _nodes(xml: str) -> list[dict[str, Any]]:
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return []
    found: list[dict[str, Any]] = []
    for node in root.iter("node"):
        found.append(
            {
                "text": node.get("text") or "",
                "desc": node.get("content-desc") or "",
                "bounds": _bounds(node.get("bounds") or ""),
                "cls": (node.get("class") or "").rsplit(".", 1)[-1],
                "click": node.get("clickable") == "true",
            }
        )
    return found


def _bounds(value: str) -> Box | None:
    match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", value or "")
    if not match:
        return None
    box = tuple(int(part) for part in match.groups())
    return box  # type: ignore[return-value]


def _center(box: Box) -> tuple[int, int]:
    return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2


def _redact(text: str) -> str:
    text = re.sub(r"\+?\d[\d\s]{8,}", "<телефон>", text)
    return re.sub(r"\d{3}\s\d{2}", "<скрыто>", text)


def _scrub(text: str, secrets: list[str]) -> str:
    """Drop saved seller values from anything returned to the caller."""
    out = text
    for secret in secrets:
        value = (secret or "").strip()
        if len(value) < 3:
            continue
        out = out.replace(value, "<скрыто>")
        digits = re.sub(r"\D", "", value)
        if len(digits) >= 4 and digits not in value:
            out = out.replace(digits, "<скрыто>")
    return _redact(out)


def title_matches_ad(title: str, text: str) -> bool:
    """True when the candidate ad text is the submitted listing.

    Bazoš shows a *truncated prefix* of the submitted title in search results
    and may append a word or two, so "every title word present in the candidate"
    fails the moment the display drops a parenthetical tail. We instead require
    the submitted title's leading significant words to appear in the candidate,
    which is robust to both truncation and appended words.
    """
    needles = [word.casefold() for word in (title or "").split() if len(word) > 3][:2]
    folded = (text or "").casefold()
    if not folded:
        return False
    if not needles:
        compact = " ".join((title or "").split()).casefold()
        return bool(compact) and compact in folded
    return all(word in folded for word in needles)


def _bazos_search_queries(title: str) -> list[str]:
    """Progressively shorter Bazoš search queries for a submitted title.

    A long title's tail words are often a parenthetical (e.g. "(preamp / audio
    interface") whose punctuation makes Bazoš's search return zero hits, so we
    try the longest clean query first and fall back to shorter prefixes.
    """
    import re

    tokens = []
    for raw in (title or "").split():
        clean = re.sub(r"^[^0-9a-zA-Z]+|[^0-9a-zA-Z]+$", "", raw)
        if len(clean) > 2:
            tokens.append(clean)
    queries = []
    for n in (4, 3, 2, 1):
        if 0 < n <= len(tokens):
            q = " ".join(tokens[:n])
            if q and q not in queries:
                queries.append(q)
    return queries


_BAZOS_SHARE_URL_RE = re.compile(r"https?://[a-z0-9-]+\.bazos\.(?:cz|sk|at|pl)/inzerat/\d+[^\s\"'<>]*")


def _extract_submitted_url(transport: Any, steps: list[str]) -> str:
    """Capture the real listing URL from the in-app Share sheet right after ADD AD."""
    xml = _read_ui(transport)
    match = _BAZOS_SHARE_URL_RE.search(xml)
    if match:
        return match.group(0)
    for target in ("SHARE", "SDÍLET", "Sdílet", "SHOW AD"):
        if _tap_visible(transport, target):
            time.sleep(1.4)
            after_xml = _read_ui(transport)
            match = _BAZOS_SHARE_URL_RE.search(after_xml)
            if match:
                _key_back(transport)
                time.sleep(0.6)
                return match.group(0)
            if target == "SHOW AD":
                share_btn = next(
                    (
                        n for n in _nodes(after_xml)
                        if n.get("bounds") and "share" in ((n.get("desc") or "") + " " + (n.get("text") or "")).lower()
                    ),
                    None,
                )
                if share_btn:
                    _tap_box(transport, share_btn["bounds"])
                    time.sleep(1.2)
                    share_xml = _read_ui(transport)
                    match = _BAZOS_SHARE_URL_RE.search(share_xml)
                    _key_back(transport)
                    time.sleep(0.6)
                    if match:
                        return match.group(0)
    return ""


def _is_recent_bazos_date(card_text: str, now: datetime | None = None) -> bool:
    """Reject clearly stale search hits (earlier calendar days) while keeping Dnes/TOP/undated hits."""
    cur = now or datetime.now(UTC)
    m = re.search(r"\[(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})\]", card_text or "")
    if not m:
        return True
    day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        hit_date = datetime(year, month, day, tzinfo=UTC).date()
    except ValueError:
        return True
    return abs((cur.date() - hit_date).days) <= 1


def _find_published_bazos_url(title: str, platform: str = "bazos_cz") -> str:
    """Find the URL of the newly submitted listing on Bazoš.

    Bazoš indexes a fresh ad with a delay and shows a truncated title prefix, so
    we retry for ~1 minute across progressively shorter, punctuation-cleaned
    queries and match the candidate loosely. Runs after the phone lease is
    released, so this wait does not consume the interactive-lease budget.
    """
    import urllib.parse
    import httpx
    from bs4 import BeautifulSoup

    domain = "www.bazos.sk" if platform == "bazos_sk" else "www.bazos.cz"
    base = "https://pc.bazos.sk" if platform == "bazos_sk" else "https://pc.bazos.cz"  # allow-hardcode
    queries = _bazos_search_queries(title)
    if not queries:
        return ""
    for _ in range(8):
        time.sleep(7.0)
        for query in queries:
            url = f"https://{domain}/search.php?hledat={urllib.parse.quote_plus(query)}"  # allow-hardcode
            try:
                resp = httpx.get(
                    url,
                    timeout=10.0,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                )
                if resp.status_code != 200:
                    continue
                soup = BeautifulSoup(resp.text, "html.parser")
                cards = soup.select(".inzeraty")
                if cards:
                    for card in cards:
                        if not _is_recent_bazos_date(card.get_text(" ", strip=True)):
                            continue
                        a = card.select_one("h2.nadpis a[href*='/inzerat/'], a[href*='/inzerat/']")
                        if a is None:
                            continue
                        href = a.get("href", "")
                        text = a.get_text(strip=True)
                        if title_matches_ad(title, text):
                            if not href.startswith("http"):
                                href = urllib.parse.urljoin(base, href)
                            return href
                    continue
                for a in soup.select("a[href*='/inzerat/']"):
                    href = a.get("href", "")
                    text = a.get_text(strip=True)
                    if title_matches_ad(title, text):
                        if not href.startswith("http"):
                            href = urllib.parse.urljoin(base, href)
                        return href
            except Exception as exc:
                log.warning("error finding published bazos url: %s", exc)
    return ""


def _result(
    ok: bool,
    steps: list[str],
    errors: list[str],
    *,
    evidence: str = "",
    dry_run: bool,
    item_code: str = "",
    final_url: str = "",
) -> dict[str, Any]:
    return {
        "ok": ok,
        "steps": steps,
        "errors": errors,
        "evidence_path": evidence,
        "final_url": final_url,
        "dry_run": dry_run,
        "channel": "android",
        "item_code": item_code,
        "timestamp": datetime.now(UTC).isoformat(),
    }


def find_ad_card_box(xml: str, title: str) -> Box | None:
    """Find bounds of an ad card matching title in profile/my-ads screen."""
    if not (xml or "").strip() or not (title or "").strip():
        return None
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return None
    parent_map = {c: p for p in root.iter() for c in p}
    q = title.lower().strip()
    words = [w for w in re.split(r"\s+", q) if len(w) >= 3]
    for node in root.iter("node"):
        text = (node.get("text") or "").lower()
        desc = (node.get("content-desc") or "").lower()
        matched = (q in text or q in desc) or (
            words and sum(1 for w in words if w in text or w in desc) >= max(1, len(words) // 2)
        )
        if matched:
            curr = node
            while curr in parent_map:
                curr = parent_map[curr]
                if curr.get("clickable") == "true":
                    b = _bounds(curr.get("bounds") or "")
                    if b:
                        return b
            b = _bounds(node.get("bounds") or "")
            if b:
                return b
    return None


def find_delete_button_box(xml: str) -> Box | None:
    """Find the cross / delete button on an ad detail or edit screen."""
    if not (xml or "").strip():
        return None
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return None
    keywords = {"smazat", "odstranit", "delete", "remove", "close", "zavřít", "zrušit", "cancel"}
    for node in root.iter("node"):
        text = (node.get("text") or "").lower()
        desc = (node.get("content-desc") or "").lower()
        rid = (node.get("resource-id") or "").lower()
        cls = node.get("class") or ""
        for kw in keywords:
            if kw in text or kw in desc or kw in rid:
                b = _bounds(node.get("bounds") or "")
                if b:
                    return b
        if "image" in cls.lower() or "button" in cls.lower():
            if "delete" in rid or "remove" in rid or "close" in rid:
                b = _bounds(node.get("bounds") or "")
                if b:
                    return b
    return None


def find_confirm_button_box(xml: str) -> Box | None:
    """Find confirmation button in deletion confirmation dialog."""
    if not (xml or "").strip():
        return None
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return None
    confirm_words = {"smazat", "ano", "potvrdit", "delete", "yes", "confirm", "ok"}
    for node in root.iter("node"):
        text = (node.get("text") or "").strip().lower()
        desc = (node.get("content-desc") or "").strip().lower()
        if text in confirm_words or desc in confirm_words:
            b = _bounds(node.get("bounds") or "")
            if b:
                return b
    return None


def bazos_android_delete_listing(
    *,
    title: str = "",
    external_id: str | None = None,
    platform: str = "bazos_cz",
    dry_run: bool = False,
    transport: Any = None,
) -> dict[str, Any]:
    """Delete / unpublish an ad from Bazoš via Android app."""
    steps: list[str] = []
    errors: list[str] = []
    own_transport = False
    evidence = ""

    if not (title or "").strip() and not external_id:
        return _result(False, steps, ["Не указан заголовок или ID объявления для удаления."], dry_run=dry_run)

    if transport is None:
        cfg = load_config().app.android_bridge.phone_broker
        transport = make_phone_broker_transport(cfg)
        # A cold Bazoš app start plus profile→ADS→card→delete→confirm can
        # exceed 30s; a revoked lease surfaces as a 409 on a later keyevent.
        transport.lease_max_duration_s = 120
        own_transport = True

    deleted = False
    try:
        if own_transport:
            transport.begin(broker_platform(platform), "interactive")
            transport.open_app()
            time.sleep(2)
            if platform in {"bazos_cz", "bazos_sk"} and not _ensure_portal(transport, platform, steps, errors):
                return _result(False, steps, errors, dry_run=dry_run)

        steps.append("navigating to profile")
        try:
            transport._tap_selector("resource-id=cz.ackee.bazos:id/bottom_nav_profile")
        except Exception:
            _tap_visible(transport, "Profile") or _tap_visible(transport, "Profil")

        time.sleep(2)
        xml = _read_ui(transport)

        if "INZERÁTY" in xml or "ADS" in xml:
            _tap_visible(transport, "ADS") or _tap_visible(transport, "INZERÁTY")
            time.sleep(1)
            xml = _read_ui(transport)

        card_box = find_ad_card_box(xml, title)
        if not card_box:
            _key_back(transport)
            xml = _read_ui(transport)
            card_box = find_ad_card_box(xml, title)

        if not card_box:
            steps.append(f"ad '{title}' not found in active listings (may already be removed)")
            evidence = _snap(transport, "ad-not-found")
            return _result(True, steps, errors, evidence=evidence, dry_run=dry_run)

        steps.append(f"found ad card: {card_box}")
        _tap_box(transport, card_box)
        time.sleep(2)
        detail_xml = _read_ui(transport)

        del_box = find_delete_button_box(detail_xml)
        if not del_box:
            errors.append("Кнопка удаления объявления (крестик) не найдена на экране деталей.")
            evidence = _snap(transport, "delete-btn-not-found")
            _key_back(transport)
            return _result(False, steps, errors, evidence=evidence, dry_run=dry_run)

        steps.append(f"found delete button: {del_box}")

        if dry_run:
            steps.append("dry_run: delete button detected, skipping confirmation")
            _key_back(transport)
            evidence = _snap(transport, "dry-run-delete")
            return _result(True, steps, errors, evidence=evidence, dry_run=True)

        _tap_box(transport, del_box)
        time.sleep(2)
        confirm_xml = _read_ui(transport)

        confirm_box = find_confirm_button_box(confirm_xml)
        if confirm_box:
            steps.append(f"found confirmation button: {confirm_box}")
            _tap_box(transport, confirm_box)
            time.sleep(2)
            steps.append("confirmed deletion of ad")
            deleted = True
        else:
            steps.append("no confirmation dialog appeared; delete button executed directly")
            deleted = True

        evidence = _snap(transport, "deleted")
    except BrokerMaintenanceError:
        errors.append("Телефон занят окном обслуживания.")
    except AndroidBridgeError as exc:
        log.warning("bazos android delete failed: %s", exc)
        err_msg = str(exc)
        if "offline" in err_msg.lower():
            errors.append("Телефон PhoneBroker офлайн. Проверьте подключение устройства.")
        elif "timed out" in err_msg.lower():
            errors.append("Превышено время ожидания PhoneBroker (30 сек).")
        else:
            errors.append(f"Ошибка связи с PhoneBroker: {err_msg}")
    finally:
        if own_transport:
            if not deleted:
                try:
                    _restore_portal(transport, steps, errors)
                except Exception:
                    errors.append(
                        "Портал Bazoš мог остаться переключённым. "
                        "Устранение: откройте App settings → Portal."
                    )
            transport.end()

    return _result(deleted or dry_run, steps, errors, evidence=evidence, dry_run=dry_run)


def bazos_android_relist_listing(
    *,
    listing_id: str = "",
    title: str = "",
    description: str = "",
    price: str = "",
    category: str = "",
    location: str = "",
    seller_name: str = "",
    item_code: str = "",
    photo_paths: list[str] | None = None,
    platform: str = "bazos_cz",
    dry_run: bool = False,
    transport: Any = None,
) -> dict[str, Any]:
    """Relist a Bazoš ad via Android app: unpublish old ad if present, then re-publish."""
    steps: list[str] = ["initiating relist"]
    if title:
        try:
            del_res = bazos_android_delete_listing(
                title=title,
                platform=platform,
                dry_run=dry_run,
                transport=transport,
            )
            steps.extend([f"delete step: {s}" for s in del_res.get("steps", [])])
        except Exception as exc:
            steps.append(f"unpublish pre-step notice: {exc}")

    pub_res = bazos_android_publish_listing(
        title=title,
        description=description,
        price=price,
        category=category,
        location=location,
        seller_name=seller_name,
        dry_run=dry_run,
        item_code=item_code,
        photo_paths=photo_paths,
        platform=platform,
    )
    steps.extend(pub_res.get("steps", []))
    pub_res["steps"] = steps
    pub_res["relisted"] = True
    return pub_res
