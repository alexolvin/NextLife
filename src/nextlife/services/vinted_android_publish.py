"""Vinted (vinted.cz) Android app publish flow via PhoneBroker."""

from __future__ import annotations

import logging
import re
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nextlife.android.transport import make_phone_broker_transport
from nextlife.core.config import PhoneBrokerConfig
from nextlife.services.bazos_android_publish import (
    _COVER_PUSH_DELAY_S,
    _photo_files,
    _restore_mtime,
    _safe_mtime,
    _stage_exif_free_photos,
    _touch_mtime_now,
)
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

logger = logging.getLogger("nextlife.vinted.android")

_VINTED_ITEM_URL = re.compile(r"https?://(?:www\.)?vinted\.[a-z.]+/items/(\d+)[^\s\"'<>]*")
_SELECTED_PHOTOS_RE = re.compile(r"vybráno\s+(\d+)\s+z\s+\d+", re.IGNORECASE)

_CONDITION_LABELS: dict[str, tuple[str, ...]] = {
    "new": ("Nový bez visačky", "Nový s visačkou"),
    "like_new": ("Velmi dobrý", "Nový bez visačky"),
    "used": ("Velmi dobrý", "Dobrý"),
    "fair": ("Dobrý", "Uspokojivý"),
}


def _save_evidence(transport: Any, tag: str) -> str:
    try:
        ev_dir = Path("/var/lib/nextlife/evidence/vinted-android")
        ev_dir.mkdir(parents=True, exist_ok=True)
        path = ev_dir / f"{tag}-{int(time.time())}.png"
        transport.screenshot(path)
        return str(path)
    except Exception:
        return ""


def _category_path_steps(category: str) -> tuple[str, ...]:
    low = (category or "").casefold()
    if any(w in low for w in ("počítač", "pocitac", "notebook", "grafic", "komponent")):
        return ("Elektronika", "Počítače a příslušenství", "Počítačové příslušenství")
    if any(w in low for w in ("sluchátk", "sluchatk", "audio", "zvuk", "hudb", "elektron")):
        return (
            "Elektronika",
            "Audio, sluchátka a hi-fi",
            "Příslušenství k audiozařízením",
            "Další audio příslušenství",
        )
    return ("Elektronika", "Další zařízení a příslušenství", "Ostatní")


def _soften_vinted_title(title: str, limit: int = 80) -> str:
    """Reduce excess ALL-CAPS tokens that trigger Vinted's uppercase validator."""
    clean = fit_text(title, limit)
    if sum(1 for ch in clean if ch.isupper()) <= 5:
        return clean

    def _fix_part(part: str) -> str:
        letters = [ch for ch in part if ch.isalpha()]
        if len(letters) >= 2 and all(ch.isupper() for ch in letters):
            return part.lower() if len(letters) <= 3 else part.capitalize()
        return part

    words = []
    for word in clean.split():
        if "-" in word:
            words.append("-".join(_fix_part(seg) for seg in word.split("-")))
        else:
            words.append(_fix_part(word))
    return fit_text(" ".join(words), limit)


def _extract_brand(title: str) -> str:
    tokens = [t.strip(",.()/ ") for t in (title or "").split() if t.strip(",.()/ ")]
    for tok in tokens:
        low = tok.lower()
        if low in ("m-audio", "maudio"):
            return "M-Audio"
    return tokens[0] if tokens else "Jiná"


def _selected_count(xml: str) -> int | None:
    match = _SELECTED_PHOTOS_RE.search(xml or "")
    return int(match.group(1)) if match else None


def _open_sell_form(transport: Any, steps: list[str], errors: list[str]) -> str:
    xml = read_ui(transport)
    discarded_initial = False
    for _ in range(6):
        low = xml.lower()
        if "nabídnout předmět" in low:
            # Close any leftover draft once so photos/fields always start clean.
            if not discarded_initial:
                discarded_initial = True
                tap_word(transport, xml, ("zavřít",), lowest=False)
                time.sleep(1.2)
                dxml = read_ui(transport)
                if tap_word(transport, dxml, ("zahodit", "neukládat", "smazat", "odejít"), lowest=False):
                    steps.append("discarded leftover Vinted draft")
                    time.sleep(1.5)
                    xml = read_ui(transport)
                    continue
                if "nabídnout předmět" in dxml.lower():
                    # Leftover sheet closed straight back or didn't need discard
                    xml = dxml
                else:
                    xml = dxml
                    continue
            steps.append("sell form open")
            return xml
        if any(w in low for w in ("zahodit", "neukládat")) and "nabídnout předmět" not in low:
            tap_word(transport, xml, ("zahodit", "neukládat"), lowest=False)
            steps.append("discarded Vinted dialog")
            time.sleep(1.5)
            xml = read_ui(transport)
            continue
        if any(w in low for w in ("najít kategorii", "vybráno", "možnosti přepravy")) and "domů" not in low:
            transport._op("keyevent", {"keycode": 4})
            time.sleep(1.2)
            xml = read_ui(transport)
            continue
        if tap_word(transport, xml, ("prodávat", "prodat"), lowest=False):
            steps.append("tapped Prodávat")
            time.sleep(2.5)
            xml = read_ui(transport)
            discarded_initial = True
            continue
        if "domů" in low and "profil" in low:
            transport._op("tap", {"x": 540, "y": 2190})
            steps.append("tapped center Prodávat")
            time.sleep(2.5)
            xml = read_ui(transport)
            discarded_initial = True
            continue
        transport._op("keyevent", {"keycode": 4})
        time.sleep(1.2)
        xml = read_ui(transport)

    errors.append(
        "Vinted: не удалось открыть экран «Nabídnout předmět». "
        f"На экране: {screen(xml)}. Объявление не отправлено."
    )
    return ""


def _select_album(transport: Any, album_name: str, steps: list[str]) -> None:
    if not album_name:
        return
    xml = read_ui(transport)
    alb = next((
        n for n in nodes(xml)
        if n.get("box") and ("nedávné fotky" in (n.get("text") or "").lower() or "fotoalba" in blob(n))
    ), None)
    if alb is None:
        return
    transport._op("tap", {"x": 540, "y": (alb["box"][1] + alb["box"][3]) // 2})
    time.sleep(1.5)
    axml = read_ui(transport)
    hit = next((
        n for n in nodes(axml)
        if n.get("box") and album_name.lower() in blob(n)
    ), None)
    if hit is None:
        axml = scroll(transport)
        hit = next((
            n for n in nodes(axml)
            if n.get("box") and album_name.lower() in blob(n)
        ), None)
    if hit is not None:
        tap(transport, hit["box"])
        steps.append(f"album {album_name[:12]}")
        time.sleep(1.5)
    else:
        transport._op("keyevent", {"keycode": 4})
        time.sleep(1.0)


def _attach_photos(transport: Any, files: list[Path], steps: list[str], errors: list[str], *, album_name: str = "") -> bool:
    xml = read_ui(transport)
    add_btn = next((
        n for n in nodes(xml)
        if "přidat fotky" in (n.get("text") or "").lower() and n.get("box")
    ), None)
    if add_btn is None:
        xml = scroll(transport, up=True)
        add_btn = next((
            n for n in nodes(xml)
            if "přidat fotky" in (n.get("text") or "").lower() and n.get("box")
        ), None)
    if add_btn is None:
        errors.append("Vinted: на форме нет кнопки «Přidat fotky». Объявление не отправлено.")
        return False

    tap(transport, add_btn["box"])
    time.sleep(2.5)
    _select_album(transport, album_name, steps)
    want = len(files)
    picked_coords: set[tuple[int, int]] = set()
    picked = 0

    for _ in range(5):
        pxml = read_ui(transport)
        if _selected_count(pxml) == want:
            picked = want
            break
        tiles = [
            n for n in nodes(pxml)
            if n.get("box") and n.get("click")
            and n["box"][1] >= 600 and n["box"][3] <= 2150
            and (n["box"][2] - n["box"][0]) >= 220 and (n["box"][3] - n["box"][1]) >= 220
            and "fotoaparát" not in blob(n) and "zavřít" not in blob(n)
        ]
        # Fallback if clickable Flag sits on parent View with child desc="Obrázek"
        if len(tiles) <= 1:
            tiles = [
                n for n in nodes(pxml)
                if n.get("box") and (n.get("desc") or "").strip().lower() == "obrázek"
                and n["box"][1] >= 600 and n["box"][3] <= 2150
            ]
        # Ignore left-most top-row Camera cell if click wrapper lacks text
        tiles = [
            n for n in tiles
            if not (n["box"][0] < 120 and n["box"][1] < 760)
        ]
        tiles.sort(key=lambda n: (n["box"][1] // 140, n["box"][0]))
        new_tap = False
        for tile in tiles:
            if picked >= want:
                break
            cx = (tile["box"][0] + tile["box"][2]) // 2
            cy = (tile["box"][1] + tile["box"][3]) // 2
            sig = (cx // 80, cy // 80)
            if sig in picked_coords:
                continue
            transport._op("tap", {"x": cx, "y": cy})
            picked_coords.add(sig)
            picked += 1
            new_tap = True
            time.sleep(0.45)
        cur_sel = _selected_count(read_ui(transport))
        if cur_sel is not None and cur_sel >= want:
            picked = cur_sel
            break
        if not new_tap:
            break
        scroll(transport)
        picked_coords.clear()

    done_xml = read_ui(transport)
    final_sel = _selected_count(done_xml)
    if (final_sel is not None and final_sel < want) or (final_sel is None and picked < want):
        _save_evidence(transport, "vinted-photos-short")
        transport._op("keyevent", {"keycode": 4})
        errors.append(
            f"Vinted: выбрано только {final_sel if final_sel is not None else picked} из {want} фото. "
            "Объявление не отправлено."
        )
        return False

    hotovo = next((
        n for n in nodes(done_xml)
        if n.get("box") and "hotovo" in (n.get("text") or "").lower()
    ), None)
    if hotovo is None:
        errors.append("Vinted: в пикере фото нет кнопки «HOTOVO». Объявление не отправлено.")
        return False
    tap(transport, hotovo["box"])
    time.sleep(2.5)
    steps.append(f"photos attached: {want}")
    return True


def _fill_title_and_description(
    transport: Any,
    *,
    title: str,
    description: str,
    steps: list[str],
    errors: list[str],
) -> bool:
    for _ in range(3):
        xml = read_ui(transport)
        if "víc o předmětu" in xml.lower() and "podrobnosti o" in xml.lower():
            break
        xml = scroll(transport, up=("víc o předmětu" not in xml.lower()))
    xml = read_ui(transport)
    vic = next((
        n for n in nodes(xml)
        if "víc o předmětu" in (n.get("text") or "").lower() and n.get("box")
    ), None)
    if vic is None:
        errors.append("Vinted: не найден блок «Víc o předmětu» (Název/Popis). Объявление не отправлено.")
        return False

    base_y = vic["box"][3]
    nazev_y = min(base_y + 135, 1950)
    transport._op("tap", {"x": 540, "y": nazev_y})
    time.sleep(0.5)
    transport._op("clear_text")
    time.sleep(0.2)
    transport._op("text", {"text": title})
    time.sleep(0.8)
    transport._op("keyevent", {"keycode": 4})
    time.sleep(0.6)
    steps.append(f"title {title[:40]}")

    # Re-read layout after closing keyboard so Popis center sits strictly
    # between Víc o předmětu and Podrobnosti o předmětu.
    xml2 = read_ui(transport)
    if "podrobnosti o" not in xml2.lower():
        xml2 = scroll(transport)
    vic2 = next((n for n in nodes(xml2) if "víc o předmětu" in (n.get("text") or "").lower() and n.get("box")), None)
    podr2 = next((n for n in nodes(xml2) if "podrobnosti o" in (n.get("text") or "").lower() and n.get("box")), None)
    if vic2 is not None and podr2 is not None:
        popis_y = (vic2["box"][3] + 290 + podr2["box"][1] - 90) // 2
    elif podr2 is not None:
        popis_y = max(350, podr2["box"][1] - 250)
    else:
        popis_y = min(base_y + 470, 2000)

    transport._op("tap", {"x": 540, "y": popis_y})
    time.sleep(0.6)
    transport._op("clear_text")
    time.sleep(0.2)
    transport._op("text", {"text": description})
    time.sleep(1.0)
    transport._op("keyevent", {"keycode": 4})
    time.sleep(0.6)
    _save_evidence(transport, "vinted-after-desc")
    steps.append("description filled")
    return True


def _find_text_row(xml: str, target_text: str, *, bottom_bias: bool = True) -> dict[str, Any] | None:
    hits = [
        n for n in nodes(xml)
        if n.get("box") and (n.get("text") or "").strip().casefold() == target_text.casefold()
        and n["box"][1] > 260 and n["box"][3] < 2140
    ]
    if not hits:
        return None
    return (max if bottom_bias else min)(hits, key=lambda n: n["box"][1])


def _tap_text_row(
    transport: Any,
    target_text: str,
    *,
    bottom_bias: bool = True,
    down_scrolls: int = 3,
    up_scrolls: int = 4,
) -> bool:
    xml = read_ui(transport)
    hit = _find_text_row(xml, target_text, bottom_bias=bottom_bias)
    if hit is not None:
        transport._op("tap", {"x": 540, "y": (hit["box"][1] + hit["box"][3]) // 2})
        time.sleep(1.5)
        return True
    for upward, limit in ((False, down_scrolls), (True, up_scrolls)):
        prev_screen = ""
        for _ in range(limit):
            xml = scroll(transport, up=upward)
            hit = _find_text_row(xml, target_text, bottom_bias=bottom_bias)
            if hit is not None:
                transport._op("tap", {"x": 540, "y": (hit["box"][1] + hit["box"][3]) // 2})
                time.sleep(1.5)
                return True
            cur_screen = screen(xml)
            if cur_screen == prev_screen:
                break
            prev_screen = cur_screen
    return False


def _pick_category(transport: Any, category: str, steps: list[str], errors: list[str]) -> bool:
    if not _tap_text_row(transport, "Kategorie", bottom_bias=True, down_scrolls=3, up_scrolls=4):
        errors.append("Vinted: не найдена строка «Kategorie». Объявление не отправлено.")
        return False

    path = _category_path_steps(category)
    picked_leaf = ""
    for step_label in path:
        found = False
        for _ in range(4):
            cxml = read_ui(transport)
            if "nabídnout předmět" in cxml.lower() and "najít kategorii" not in cxml.lower():
                found = True
                break
            hit = next((
                n for n in nodes(cxml)
                if n.get("box") and n["box"][1] > 420
                and (n.get("text") or "").strip().casefold() == step_label.casefold()
            ), None)
            if hit is not None:
                transport._op("tap", {"x": 540, "y": (hit["box"][1] + hit["box"][3]) // 2})
                picked_leaf = step_label
                found = True
                time.sleep(1.6)
                break
            scroll(transport)
        if not found:
            _save_evidence(transport, "vinted-cat-miss")
            errors.append(
                f"Vinted: в дереве категорий не найден шаг «{step_label}». "
                "Объявление не отправлено."
            )
            return False

    if "nabídnout předmět" not in read_ui(transport).lower():
        # Some branches have an extra leaf level ("Další ..." / "Ostatní")
        for _ in range(2):
            cxml = read_ui(transport)
            if "nabídnout předmět" in cxml.lower():
                break
            extra = next((
                n for n in nodes(cxml)
                if n.get("box") and n["box"][1] > 420
                and any(w in (n.get("text") or "").lower() for w in ("další", "ostatní"))
            ), None)
            if extra is not None:
                transport._op("tap", {"x": 540, "y": (extra["box"][1] + extra["box"][3]) // 2})
                picked_leaf = (extra.get("text") or "").strip() or picked_leaf
                time.sleep(1.6)
            else:
                scroll(transport)
    if "nabídnout předmět" not in read_ui(transport).lower():
        _save_evidence(transport, "vinted-cat-incomplete")
        errors.append(
            f"Vinted: дерево категорий не завершилось возвратом в форму (на экране: {screen(read_ui(transport))}). "
            "Объявление не отправлено."
        )
        return False

    steps.append(f"category {picked_leaf}")
    return True


def _pick_brand(transport: Any, title: str, steps: list[str]) -> None:
    if not _tap_text_row(transport, "Značka", bottom_bias=False, down_scrolls=2, up_scrolls=2):
        return
    zxml = read_ui(transport)
    _save_evidence(transport, "vinted-znacka")
    brand = _extract_brand(title)
    ed = next((n for n in nodes(zxml) if n["cls"] == "EditText" and n.get("box")), None)
    if ed is not None:
        type_into(transport, ed["box"], brand)
        time.sleep(1.5)
        zxml = read_ui(transport)
    # Tap matching brand row below search bar (y > 500)
    hit = next((
        n for n in nodes(zxml)
        if n.get("box") and n["box"][1] > 500
        and brand.casefold() in (n.get("text") or "").casefold()
    ), None)
    if hit is None:
        hit = next((
            n for n in nodes(zxml)
            if n.get("box") and n["box"][1] > 500
            and any(w in (n.get("text") or "").lower() for w in ("jiná", "jina", "bez značky", "neznámá"))
        ), None)
    if hit is not None:
        transport._op("tap", {"x": 540, "y": (hit["box"][1] + hit["box"][3]) // 2})
        steps.append(f"brand {(hit.get('text') or brand)[:30]}")
        time.sleep(1.5)
    else:
        transport._op("keyevent", {"keycode": 4})
        time.sleep(1.0)


def _pick_condition(transport: Any, condition_key: str, steps: list[str], errors: list[str]) -> bool:
    if not _tap_text_row(transport, "Stav", bottom_bias=False, down_scrolls=3, up_scrolls=4):
        _save_evidence(transport, "vinted-no-stav")
        errors.append(
            f"Vinted: не найдено обязательное поле «Stav» (на экране: {screen(read_ui(transport))}). "
            "Объявление не отправлено."
        )
        return False
    cands = _CONDITION_LABELS.get((condition_key or "used").lower(), _CONDITION_LABELS["used"])
    for _ in range(3):
        sxml = read_ui(transport)
        for cand in cands:
            hit = next((
                n for n in nodes(sxml)
                if n.get("box") and n["box"][1] > 380
                and (n.get("text") or "").strip().casefold() == cand.casefold()
            ), None)
            if hit is not None:
                transport._op("tap", {"x": 540, "y": (hit["box"][1] + hit["box"][3]) // 2})
                steps.append(f"condition {cand}")
                time.sleep(1.5)
                return True
        scroll(transport)
    transport._op("keyevent", {"keycode": 4})
    errors.append("Vinted: не удалось выбрать состояние в «Stav». Объявление не отправлено.")
    return False


def _fill_price(transport: Any, clean_price: str, steps: list[str], errors: list[str]) -> bool:
    # Two "Cena" TextViews exist on form: section heading above and clickable row below.
    xml = read_ui(transport)
    for _ in range(3):
        hits = [
            n for n in nodes(xml)
            if n.get("box") and (n.get("text") or "").strip().casefold() == "cena"
            and n["box"][1] > 280 and n["box"][3] < 2080
        ]
        if len(hits) >= 2:
            row = max(hits, key=lambda n: n["box"][1])
            transport._op("tap", {"x": 540, "y": (row["box"][1] + row["box"][3]) // 2})
            time.sleep(1.5)
            break
        xml = scroll(transport)
    else:
        errors.append("Vinted: не найдена строка ввода цены «Cena». Объявление не отправлено.")
        return False

    cxml = read_ui(transport)
    _save_evidence(transport, "vinted-cena")
    ed = next((n for n in nodes(cxml) if n["cls"] == "EditText" and n.get("box")), None)
    if ed is None:
        # Compose numeric modal may expose no EditText; tap center-top input area
        transport._op("tap", {"x": 540, "y": 500})
        time.sleep(0.4)
        transport._op("clear_text")
        transport._op("text", {"text": clean_price})
    else:
        type_into(transport, ed["box"], clean_price)
    time.sleep(0.8)
    confirm_xml = read_ui(transport)
    if not tap_word(transport, confirm_xml, ("hotovo", "uložit", "ulozit", "potvrdit"), lowest=True):
        transport._op("keyevent", {"keycode": 4})
        time.sleep(0.8)
        if "nabídnout předmět" not in read_ui(transport).lower():
            tap_word(transport, read_ui(transport), ("hotovo", "uložit", "potvrdit"), lowest=True)
    time.sleep(1.2)
    steps.append(f"price {clean_price}")
    return True


_STEP_PUSH_DELAY_S = 1.1


def _push_ordered_photos(transport: Any, files: list[Path]) -> str:
    """Push EXIF-stripped lot photos in reverse order so album grid puts cover first.

    Gallery albums list media newest-first by EXIF ``DateTimeOriginal`` then
    filesystem/MediaStore timestamp (1s resolution). Stripping EXIF and pushing
    from last to first with ``>1s`` spacing (and ``_COVER_PUSH_DELAY_S`` before
    index 0) forces cover into tile #1 and keeps photos 2..N in order.
    """
    album_name = ""
    saved_mtimes = [(p, _safe_mtime(p)) for p in files]
    try:
        with tempfile.TemporaryDirectory(prefix="vinted_photos_") as tmp_dir:
            staged = _stage_exif_free_photos(files, Path(tmp_dir))
            for idx in range(len(staged) - 1, -1, -1):
                cur = staged[idx]
                _touch_mtime_now(cur)
                res = transport.push_media([cur])
                dir_path = (res.get("directory") or "").rstrip("/")
                if dir_path:
                    album_name = dir_path.rsplit("/", 1)[-1]
                if idx > 1:
                    time.sleep(_STEP_PUSH_DELAY_S)
                elif idx == 1:
                    time.sleep(_COVER_PUSH_DELAY_S)
    finally:
        for orig_path, mtime in saved_mtimes:
            _restore_mtime(orig_path, mtime)
    return album_name


def _verify_shipping_selected(transport: Any, steps: list[str]) -> None:
    xml = scroll(transport)
    if "5 kg" in xml.lower() or "10 kg" in xml.lower() or "20 kg" in xml.lower():
        steps.append("shipping Velikost zásilky set")
        return
    if _tap_text_row(transport, "Velikost zásilky", bottom_bias=False, down_scrolls=2, up_scrolls=2):
        pxml = read_ui(transport)
        hit = next((n for n in nodes(pxml) if n.get("box") and "5 kg" in (n.get("text") or "").lower()), None)
        if hit is not None:
            transport._op("tap", {"x": 540, "y": (hit["box"][1] + hit["box"][3]) // 2})
            time.sleep(0.8)
        tap_word(transport, read_ui(transport), ("hotovo",), lowest=True)
        time.sleep(1.0)
        steps.append("shipping 5 kg selected")


def _submit_and_verify(transport: Any, title: str, steps: list[str], errors: list[str]) -> tuple[str, str]:
    xml = read_ui(transport)
    vyst = next((
        n for n in nodes(xml)
        if n.get("box") and (n.get("text") or "").strip().casefold() == "vystavit"
    ), None)
    if vyst is None:
        errors.append("Vinted: не найдена кнопка «Vystavit». Объявление не отправлено.")
        return "", ""

    _save_evidence(transport, "vinted-before-submit")
    transport._op("tap", {"x": 540, "y": (vyst["box"][1] + vyst["box"][3]) // 2})
    steps.append("tapped Vystavit")
    time.sleep(5.0)
    after = read_ui(transport)
    _save_evidence(transport, "vinted-after-submit")
    low = after.lower()

    if "nabídnout předmět" in low:
        errors.append(
            "Vinted: после нажатия «Vystavit» форма осталась открытой (проверьте обязательные поля). "
            f"На экране: {screen(after)}. Объявление не отмечено опубликованным."
        )
        return "", ""

    steps.append("form submitted")
    if "předmět vystaven" in low or "vystavit další" in low:
        tap_word(transport, after, ("později", "pozdeji"), lowest=True)
        steps.append("listing created banner closed")
        time.sleep(2.5)
        after = read_ui(transport)
        low = after.lower()

    # Try harvesting URL directly or via live web catalog search (which exposes exact /items/<id>-... URL)
    direct = _VINTED_ITEM_URL.search(after)
    if direct:
        return direct.group(0), direct.group(1)

    try:
        from nextlife.connectors.vinted import VintedConnector
        from nextlife.core.config import load_config

        cfg = load_config()
        vconn = VintedConnector(cfg.marketplaces["vinted"])
        words_check = [w.casefold() for w in re.split(r"\W+", title) if len(w) > 2][:3]
        for attempt_delay in (1.5, 3.0):
            for hit in vconn.search(title, limit=10):
                if sum(w in (hit.title or "").casefold() for w in words_check) >= 2:
                    m_url = _VINTED_ITEM_URL.search(hit.external_url or "")
                    if m_url:
                        steps.append("verified in live catalog")
                        return hit.external_url, m_url.group(1)
            time.sleep(attempt_delay)
    except Exception:
        pass

    if tap_word(transport, after, ("profil",), lowest=True):
        time.sleep(2.5)
    words = [w.casefold() for w in re.split(r"\W+", title) if len(w) > 2][:3]
    for _ in range(3):
        pxml = read_ui(transport)
        m = _VINTED_ITEM_URL.search(pxml)
        if m:
            return m.group(0), m.group(1)
        card = next((
            n for n in nodes(pxml)
            if n.get("box") and sum(w in blob(n) for w in words) >= 2
        ), None)
        if card is not None:
            tap(transport, card["box"])
            steps.append("opened Vinted item")
            time.sleep(2.0)
            dxml = read_ui(transport)
            m2 = _VINTED_ITEM_URL.search(dxml)
            if m2:
                return m2.group(0), m2.group(1)
            # Open share submenu from item screen
            if tap_word(transport, dxml, ("sdílet", "sdilet", "další možnosti", "více"), lowest=False):
                time.sleep(1.5)
                sxml = read_ui(transport)
                m3 = _VINTED_ITEM_URL.search(sxml)
                if m3:
                    return m3.group(0), m3.group(1)
                _save_evidence(transport, "vinted-share-sheet")
            return "", f"vinted_{int(time.time())}"
        scroll(transport)

    errors.append(
        "Vinted: форма «Vystavit» закрылась, но карточка/ссылка товара не найдена в «Profil». "
        "Статус остался FAILED до подтверждения ссылки."
    )
    return "", ""


def vinted_android_publish_listing(
    *,
    title: str,
    description: str,
    price: str,
    category: str = "Elektronika / Sluchátka a přenosné audio",
    condition_key: str = "used",
    dry_run: bool = False,
    item_code: str = "",
    photo_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Publish one item on Vinted CZ via PhoneBroker Android app."""
    short_title = _soften_vinted_title(title, 80)
    clean_price = _parse_price_czk(price)
    body = (description or "").strip()[:5000]
    files = _photo_files(photo_paths, item_code)[:20]

    steps: list[str] = []
    errors: list[str] = []
    if not short_title or not body or not clean_price:
        return {
            "ok": False,
            "steps": steps,
            "errors": ["Не заполнены заголовок, описание или цена для Vinted."],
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
            "steps": ["dry_run_validated_vinted_inputs", f"photos:{len(files)}", f"price:{clean_price}"],
            "errors": [],
            "final_url": "https://www.vinted.cz/items/dry-run",  # allow-hardcode
            "external_id": f"dry_vinted_{item_code}",
            "dry_run": True,
            "channel": "android",
            "item_code": item_code,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    if not files:
        return {
            "ok": False,
            "steps": steps,
            "errors": ["Нет фотографий лота для Vinted."],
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
    transport.begin("vinted")
    try:
        transport._op("launch")
        time.sleep(2.5)
        album_name = _push_ordered_photos(transport, files)
        steps.append(f"photos pushed: {len(files)}")
        time.sleep(2.0)

        if _open_sell_form(transport, steps, errors):
            if _attach_photos(transport, files, steps, errors, album_name=album_name):
                if _fill_title_and_description(transport, title=short_title, description=body, steps=steps, errors=errors):
                    if _pick_category(transport, category, steps, errors):
                        _pick_brand(transport, short_title, steps)
                        if _pick_condition(transport, condition_key, steps, errors):
                            if _fill_price(transport, clean_price, steps, errors):
                                _verify_shipping_selected(transport, steps)
                                final_url, external_id = _submit_and_verify(transport, short_title, steps, errors)
                                if not final_url and not errors:
                                    errors.append(
                                        "Vinted: товар открылся в профиле, но URL vinted.cz/items/... "
                                        "не извлечён с экрана. Проверьте объявление на телефоне."
                                    )
    except Exception as exc:
        evidence_path = _save_evidence(transport, "vinted-exc")
        errors.append(f"Vinted остановился: {type(exc).__name__}: {exc}")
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
