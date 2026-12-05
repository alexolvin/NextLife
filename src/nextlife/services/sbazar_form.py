"""Fill the SBazar create sheet and publish one offer."""

from __future__ import annotations

import re
import time
from typing import Any

from nextlife.core.secrets import lookup_env
from nextlife.services.llm_filter import get_secrets
from nextlife.services.sbazar_ui import (
    blob,
    edit_near,
    file_row,
    find_named_file,
    fit_text,
    leave_draft,
    nodes,
    offer_url,
    read_ui,
    screen,
    scroll,
    tap,
    tap_word,
    type_into,
)

_PUBLISH = ("zveřejnit", "zverejnit")
_LEAF = "Zvuková aparatura"


def _stopped(errors: list[str], text: str) -> str:
    errors.append(text)
    return ""


def _resume(transport: Any) -> str:
    """The overview screen hides the camera. Reopen SBazar and return that UI."""
    xml = read_ui(transport)
    low = screen(xml).lower()
    if "recents" in low or "clear all" in low:
        tap_word(transport, xml, ("sbazar",), lowest=False)
        time.sleep(1.3)
        xml = read_ui(transport)
    return xml


def _on_camera(xml: str) -> bool:
    low = screen(xml).lower()
    return "z galerie" in low or "hotovo" in low or "titulní fotka" in low or "titulni fotka" in low

def _close_drawer(transport: Any) -> str:
    xml = read_ui(transport)
    for node in nodes(xml):
        box = node.get("box")
        if not box or not node.get("click"):
            continue
        name = blob(node)
        wide = 80 < box[1] < 1800 and box[3] - box[1] > 40 and box[2] - box[0] > 200
        if wide and ("bug reports" in name or "show roots" in name):
            transport._op("keyevent", {"keycode": 4})
            time.sleep(0.6)
            return read_ui(transport)
    return xml

def _tap_name(transport: Any, box: tuple[int, int, int, int]) -> None:
    x = min(max(box[0] + 140, 240), 560)
    y = min(max((box[1] + box[3]) // 2, 320), 1900)
    transport._op("tap", {"x": x, "y": y})


def _find_file(transport: Any, name: str) -> str:
    _close_drawer(transport)
    return find_named_file(transport, name)


def _attach_photos(transport: Any, names: list[str], steps: list[str], errors: list[str]) -> bool:
    if not names:
        errors.append("У объявления нет фотографий. Объявление не отправлено. Устранение: добавьте снимки лота.")
        return False
    if not tap_word(transport, read_ui(transport), ("nahrát média", "nahrat media")):
        errors.append(f"На форме SBazar нет «Nahrát média». На экране: {screen(read_ui(transport))}.")
        return False
    time.sleep(1.3)
    for index, name in enumerate(names):
        xml = _resume(transport)
        for _ in range(2):
            low_cam = screen(xml).lower()
            if _on_camera(xml):
                break
            if any(m in low_cam for m in ("bug reports", "browse files", "show roots")):
                transport._op("keyevent", {"keycode": 4})
                time.sleep(1.0)
                xml = _resume(transport)
            else:
                break
        if not _on_camera(xml) and ("nahrát média" in screen(xml).lower() or "nahrat media" in screen(xml).lower()):
            tap_word(transport, xml, ("nahrát média", "nahrat media"))
            time.sleep(1.2)
            xml = read_ui(transport)
        if not tap_word(transport, xml, ("z galerie",)):
            errors.append(
                f"После {index} фото нет галереи. Файл {name} не выбран. "
                f"Объявление не отправлено. На экране: {screen(xml)}."
            )
            return False
        time.sleep(1.5)
        xml = _find_file(transport, name)
        row = file_row(xml, name)
        if row is None:
            visible = [
                (node.get("text") or "").split("\n")[0]
                for node in nodes(xml) if (node.get("text") or "").lower().endswith((".jpg", ".jpeg", ".png"))
            ]
            shown = ", ".join(visible[:8]) or "ни одного jpg"
            errors.append(f"В галерее SBazar нет файла {name}. Чужой файл не выбирался. В списке: {shown}.")
            return False
        _tap_name(transport, row["box"])
        steps.append(f"photo {index + 1}: {name}")
        time.sleep(1.5)
        xml = _resume(transport)
        if not _on_camera(xml):
            xml = _close_drawer(transport)
            again = file_row(xml, name)
            if again is not None:
                _tap_name(transport, again["box"])
                time.sleep(1.5)
                xml = _resume(transport)
        if not _on_camera(xml):
            errors.append(
                f"После фото {index + 1} SBazar ушёл с камеры. Объявление не отправлено. На экране: {screen(xml)}."
            )
            return False
    if not tap_word(transport, read_ui(transport), ("hotovo",)):
        errors.append(f"Нет «Hotovo» после выбора фото. На экране: {screen(read_ui(transport))}.")
        return False
    time.sleep(1.4)
    shown = screen(read_ui(transport)).lower()
    if "titulní" not in shown and "titulni" not in shown:
        errors.append(f"После «Hotovo» нет титульного фото. На экране: {screen(read_ui(transport))}.")
        return False
    steps.append(f"photos attached: {len(names)}")
    return True


def _set_location(transport: Any, psc: str, steps: list[str], errors: list[str]) -> bool:
    xml = read_ui(transport)
    if not tap_word(transport, xml, ("zadat lokalitu",)):
        xml = scroll(transport)
        if not tap_word(transport, xml, ("zadat lokalitu",)):
            errors.append("На форме SBazar нет «Zadat lokalitu». Объявление не отправлено.")
            return False
    time.sleep(1.0)
    edit = next((node for node in nodes(read_ui(transport)) if node["cls"] == "EditText" and node.get("box")), None)
    if edit is None:
        errors.append("Поиск локации SBazar не открылся. Объявление не отправлено.")
        return False
    type_into(transport, edit["box"], psc)
    time.sleep(1.3)
    xml = read_ui(transport)
    skip = ("použít aktuální", "pouzit aktualni", "zaměřit", "zamerit", "vymazat", "zpět", "zpet")
    rows = []
    for node in nodes(xml):
        label = (node.get("text") or node.get("desc") or "").strip()
        if (
            node.get("box")
            and node["box"][1] > 220
            and node["cls"] != "EditText"
            and label
            and not label.split("\n", 1)[0].replace(" ", "").isdigit()
            and not any(word in blob(node) for word in skip)
        ):
            rows.append((node, label))
    pool = [item for item in rows if item[0].get("click")] or rows
    if not pool:
        errors.append(f"По индексу SBazar не показал место. На экране: {screen(xml)}.")
        return False
    choice_node, choice_label = min(pool, key=lambda item: item[0]["box"][1])
    tap(transport, choice_node["box"])
    steps.append("location " + choice_label.split("\n")[0][:80])
    time.sleep(1.0)
    return True


def _in_category_picker(xml: str) -> bool:
    low = screen(xml).lower()
    if any(m in low for m in ("popisek", "lokalita", "co prodáváte", "co prodavate", "cena dohodou")):
        return False
    return any(
        m in low
        for m in ("hledat kategorii", "auto-moto", "hudba, knihy", "všechny kategorie", "vsechny kategorie")
    )


def _select_leaf(transport: Any, leaf: str) -> bool:
    xml = read_ui(transport)
    if not _in_category_picker(xml):
        return False
    queries = [leaf]
    first_word = leaf.split()[0].strip() if leaf.split() else ""
    if first_word and first_word.casefold() != leaf.casefold():
        queries.append(first_word)
    for query in queries:
        edit = next(
            (node for node in nodes(xml) if node["cls"] == "EditText" and node.get("box") and node["box"][1] < 450),
            None,
        )
        if edit is None:
            return False
        type_into(transport, edit["box"], query)
        time.sleep(1.5)
        xml = read_ui(transport)
        if "nepodařilo" in screen(xml).lower():
            continue
        node = next((
            item for item in nodes(xml)
            if item.get("box") and item.get("click") and item["cls"] != "EditText"
            and item["box"][1] > 430 and leaf.casefold() in blob(item)
        ), None)
        if node is None:
            continue
        tap(transport, node["box"])
        for _ in range(3):
            time.sleep(0.8)
            after = read_ui(transport)
            if leaf.casefold() in after.casefold() and not _in_category_picker(after):
                return True
        xml = read_ui(transport)
    return False


def _open_category_picker(transport: Any, leaf: str, steps: list[str]) -> str:
    """Open SBazar category picker or select a suggested category radio directly.

    Returns 'picked' if a suggestion matched directly, 'opened' if the picker
    modal is now open, or '' if not found.
    """
    xml = read_ui(transport)
    for _ in range(5):
        sugg = next((
            node for node in nodes(xml)
            if node.get("box") and node.get("click") and node["cls"] == "Button"
            and leaf.casefold() in blob(node)
        ), None)
        if sugg is not None:
            tap(transport, sugg["box"])
            time.sleep(0.8)
            steps.append("category " + leaf)
            return "picked"
        other = [
            node for node in nodes(xml)
            if node.get("box") and node.get("click") and "vybrat jinou" in blob(node)
        ]
        if other:
            bx = max(other, key=lambda n: n["box"][3])["box"]
            low_screen = screen(xml).lower()
            if bx[3] <= 2150 and ("kontaktn" in low_screen or "telefon" in low_screen or "zobrazit" in low_screen):
                tx = min(bx[0] + 180, (bx[0] + bx[2]) // 2)
                ty = max(bx[1] + 20, bx[3] - 35)
                transport._op("tap", {"x": tx, "y": ty})
                time.sleep(1.5)
                if _in_category_picker(read_ui(transport)):
                    return "opened"
        clickable_hdr = [
            node for node in nodes(xml)
            if node.get("box") and node.get("click") and "vyberte kategorii" in blob(node)
        ]
        if clickable_hdr:
            tap(transport, clickable_hdr[0]["box"])
            time.sleep(1.5)
            if _in_category_picker(read_ui(transport)):
                return "opened"
        xml = scroll(transport)
    return ""


def _pick_category(transport: Any, category: str, steps: list[str], errors: list[str]) -> bool:
    parts = [part.strip() for part in (category or "").replace("/", " > ").split(">") if part.strip()]
    leaf = parts[-1] if parts else ""
    if not leaf:
        errors.append("У объявления нет категории SBazar. Объявление не отправлено.")
        return False
    state = _open_category_picker(transport, leaf, steps)
    if state == "picked":
        return True
    if state != "opened":
        errors.append("На форме SBazar нет кнопки выбора категории («Vyberte kategorii» / «Vybrat jinou kategorii»). Объявление не отправлено.")
        return False
    chosen = ""
    if _select_leaf(transport, leaf):
        chosen = leaf
    else:
        settled = read_ui(transport)
        if leaf.casefold() in settled.casefold() and not _in_category_picker(settled):
            chosen = leaf
    if not chosen and any(word in category.casefold() for word in ("zvuk", "audio", "hudeb")) and _select_leaf(transport, _LEAF):
        chosen = _LEAF
    if chosen:
        steps.append("category " + chosen)
        return True
    errors.append(
        f"В категориях SBazar нет «{leaf}». Объявление не отправлено. На экране: {screen(read_ui(transport))}. "
        "Устранение: выберите «Zvuková aparatura» в поиске категорий."
    )
    return False


def _checkbox(xml: str, words: tuple[str, ...]) -> dict[str, Any] | None:
    return next((
        item for item in nodes(xml)
        if item["cls"] == "CheckBox" and item.get("box") and any(word in blob(item) for word in words)
    ), None)


def _set_box(transport: Any, words: tuple[str, ...], want: bool, steps: list[str]) -> bool:
    node = _checkbox(read_ui(transport), words)
    if node is None:
        return False
    if bool(node.get("checked")) != want:
        tap(transport, node["box"])
        steps.append(("on " if want else "off ") + words[0])
        time.sleep(0.4)
    fresh = _checkbox(read_ui(transport), words)
    return fresh is not None and bool(fresh.get("checked")) == want


def _seller(seller_phone: str) -> tuple[str, str]:
    secrets = get_secrets()
    psc = re.sub(r"\D", "", secrets.get("SELLER_PSC") or "")
    raw_phone = seller_phone or secrets.get("SELLER_PHONE") or secrets.get("BAZOS_PHONE") or ""
    phone = re.sub(r"\D", "", raw_phone or lookup_env("BAZOS_CZ_ACCOUNT_PHONE") or "")
    return psc, phone[-9:] if len(phone) >= 9 else phone


def _price_landed(xml: str, clean_price: str) -> bool:
    for node in nodes(xml):
        if node["cls"] == "EditText" and re.sub(r"\D", "", node["text"]) == clean_price:
            return True
    return False


def _parse_price_czk(price: str) -> str:
    raw = (price or "").strip().replace(",", ".")
    try:
        return str(int(round(float(raw))))
    except ValueError:
        return re.sub(r"\D", "", price or "")


def complete_sbazar_form(
    transport: Any,
    *,
    title: str,
    description: str,
    price: str,
    category: str,
    photo_names: list[str],
    steps: list[str],
    errors: list[str],
    seller_phone: str = "",
) -> str:
    short_title = fit_text(title, 50)
    body = (description or "").strip()[:2000]
    clean_price = _parse_price_czk(price)
    psc, phone = _seller(seller_phone)
    if not short_title or not body or not clean_price:
        leave_draft(transport)
        return _stopped(errors, "Не заполнены заголовок, описание или цена. Объявление не отправлено.")
    if "zásilkovna" not in body.casefold() and "zasilkovna" not in body.casefold():
        leave_draft(transport)
        return _stopped(errors, "В описании нет доставки «Zásilkovna». Объявление не отправлено.")
    if len(psc) < 5 or len(phone) != 9:
        leave_draft(transport)
        return _stopped(
            errors,
            "Для SBazar нужны индекс продавца (5 цифр) и телефон (9 цифр). Объявление не отправлено. "
            "Устранение: Настройки → данные продавца.",
        )
    try:
        if not _attach_photos(transport, photo_names, steps, errors):
            leave_draft(transport)
            return ""
        xml = read_ui(transport)
        title_box = edit_near(xml, ("co prodáváte", "co prodavate"))
        if title_box is None:
            title_box = next((node for node in nodes(xml) if node["cls"] == "EditText" and node.get("box")), None)
        if title_box is None:
            leave_draft(transport)
            return _stopped(errors, "Нет поля названия SBazar. Объявление не отправлено.")
        type_into(transport, title_box["box"], short_title)
        steps.append(f"title {short_title}")
        desc_box = None
        xml = read_ui(transport)
        for _ in range(4):
            desc_box = edit_near(xml, ("popisek",))
            if desc_box:
                break
            xml = scroll(transport)
        if desc_box is None:
            leave_draft(transport)
            return _stopped(errors, "Нет поля «Popisek». Объявление не отправлено.")
        type_into(transport, desc_box["box"], body)
        written = read_ui(transport)
        if "zásilkovna" not in written.casefold() and "zasilkovna" not in written.casefold():
            leave_draft(transport)
            return _stopped(errors, "Строка доставки «Zásilkovna» не попала в описание. Объявление не отправлено.")
        steps.append("description with delivery")
        if not _set_location(transport, psc, steps, errors):
            leave_draft(transport)
            return ""
        xml = read_ui(transport)
        price_box = edit_near(xml, ("kč", "kc")) or edit_near(scroll(transport), ("kč", "kc"))
        if price_box is None:
            leave_draft(transport)
            return _stopped(errors, "Нет поля цены рядом с «Kč». Объявление не отправлено.")
        type_into(transport, price_box["box"], clean_price)
        if not _price_landed(read_ui(transport), clean_price):
            leave_draft(transport)
            return _stopped(errors, f"Цена {clean_price} Kč не попала в поле. Объявление не отправлено.")
        steps.append(f"price {clean_price}")
        if not _pick_category(transport, category, steps, errors):
            leave_draft(transport)
            return ""
        scroll(transport, up=True)
        _set_box(transport, ("cena dohodou",), False, steps)
        _set_box(transport, ("zdarma",), False, steps)
        xml = read_ui(transport)
        typed_phone = shown = agreed = False
        for _ in range(5):
            if not typed_phone:
                phone_box = edit_near(xml, ("+420",))
                if phone_box is not None:
                    type_into(transport, phone_box["box"], phone)
                    typed_phone = True
                    steps.append("phone filled")
                    xml = read_ui(transport)
            shown = _set_box(transport, ("zobrazit telefon",), True, steps) or shown
            agreed = _set_box(transport, ("souhlasím", "souhlasim"), True, steps) or agreed
            if typed_phone and shown and agreed:
                break
            xml = scroll(transport)
        low_now = screen(read_ui(transport)).lower()
        if any(
            marker in low_now
            for marker in (
                "telefon není ověřen",
                "telefon neni overen",
                "odeslat ověřovací sms",
                "odeslat overovaci sms",
            )
        ):
            leave_draft(transport)
            return _stopped(
                errors,
                f"SBazar требует SMS-подтверждения телефона +420 {phone} («Telefon není ověřený»). "
                "Объявление не отправлено. "
                "Устранение: откройте SBazar на телефоне, подтвердите номер через «Odeslat ověřovací SMS» / «Ověřit profil» и повторите публикацию.",
            )
        if not typed_phone:
            leave_draft(transport)
            return _stopped(errors, "Нет поля телефона SBazar. Объявление не отправлено.")
        if not shown:
            leave_draft(transport)
            return _stopped(errors, "Флажок «Zobrazit telefon» не включился. «Zveřejnit» не нажималась.")
        if not agreed and not _set_box(transport, ("souhlasím", "souhlasim"), True, steps):
            leave_draft(transport)
            return _stopped(errors, "Флажок согласия SBazar не включился. «Zveřejnit» не нажималась.")
        xml = read_ui(transport)
        if not tap_word(transport, xml, _PUBLISH):
            xml = scroll(transport)
            if not tap_word(transport, xml, _PUBLISH):
                leave_draft(transport)
                return _stopped(errors, f"Нет кнопки «Zveřejnit». На экране: {screen(xml)}.")
        steps.append("tapped Zveřejnit")
        time.sleep(4.0)
        after = screen(read_ui(transport)).lower()
        if "co prodáváte" in after or "vyberte kategorii" in after:
            shown_now = screen(read_ui(transport))
            leave_draft(transport)
            return _stopped(
                errors,
                "«Zveřejnit» нажата, форма всё ещё открыта. Объявление не подтверждено. "
                f"На экране: {shown_now}.",
            )
        steps.append("form closed")
        url = offer_url(transport, short_title, steps)
        if not url:
            return _stopped(
                errors,
                "Форма SBazar закрылась после «Zveřejnit», но ссылка на объявление не прочитана. "
                "Оно не отмечено опубликованным. Устранение: откройте «Můj profil» и проверьте, нет ли его уже.",
            )
        steps.append("url " + url)
        return url
    except Exception as exc:
        errors.append(f"SBazar остановился: {type(exc).__name__}: {exc}. Объявление не отмечено опубликованным.")
        leave_draft(transport)
        return ""
