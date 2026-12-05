"""Accessibility helpers for the SBazar Android form."""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ElementTree
from typing import Any

_URL = re.compile(r"https?://(?:www\.)?sbazar\.cz/inzerat/\d+[^\s\"'<]*")


def fit_text(text: str, limit: int) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    short = clean[:limit].rsplit(" ", 1)[0].strip(" ,-/(")
    return short or clean[:limit]


def nodes(xml: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return found
    for node in root.iter("node"):
        bounds = node.get("bounds") or ""
        match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
        found.append({
            "text": (node.get("text") or "").strip(),
            "desc": (node.get("content-desc") or "").strip(),
            "click": node.get("clickable") == "true",
            "checked": node.get("checked") == "true",
            "cls": (node.get("class") or "").rsplit(".", 1)[-1],
            "box": tuple(int(part) for part in match.groups()) if match else None,
        })
    return found


def read_ui(transport: Any) -> str:
    return transport._op("ui_dump").get("xml") or ""


def blob(node: dict[str, Any]) -> str:
    return f"{node.get('text') or ''} {node.get('desc') or ''}".lower()


def screen(xml: str) -> str:
    parts: list[str] = []
    for node in nodes(xml):
        for raw in (node["text"], node["desc"]):
            item = re.sub(r"\+?\d[\d\s]{4,}", "<num>", (raw or "").strip())
            if item and item not in parts:
                parts.append(item)
    return ", ".join(parts[:12]) or "пусто"


def tap(transport: Any, box: tuple[int, int, int, int]) -> None:
    transport._op("tap", {"x": (box[0] + box[2]) // 2, "y": (box[1] + box[3]) // 2})


def tap_word(transport: Any, xml: str, words: tuple[str, ...], *, lowest: bool = True) -> bool:
    hits = [
        node for node in nodes(xml)
        if node.get("box") and any(word in blob(node) for word in words)
    ]
    pool = [node for node in hits if node.get("click")] or hits
    if not pool:
        return False
    chosen = (max if lowest else min)(pool, key=lambda node: node["box"][1])
    tap(transport, chosen["box"])
    return True


def edit_near(xml: str, words: tuple[str, ...]) -> dict[str, Any] | None:
    labels = [
        node for node in nodes(xml)
        if node.get("box") and node["cls"] != "EditText" and any(word in blob(node) for word in words)
    ]
    edits = [node for node in nodes(xml) if node["cls"] == "EditText" and node.get("box")]
    best, best_dy = None, 340.0
    for label in labels:
        mid = (label["box"][1] + label["box"][3]) / 2
        for edit in edits:
            dy = abs((edit["box"][1] + edit["box"][3]) / 2 - mid)
            if dy < best_dy:
                best, best_dy = edit, dy
    return best


def type_into(transport: Any, box: tuple[int, int, int, int], value: str) -> None:
    tap(transport, box)
    time.sleep(0.3)
    transport._op("clear_text")
    time.sleep(0.2)
    if value:
        transport._op("text", {"text": value})
        time.sleep(0.4)


def scroll(transport: Any, *, up: bool = False, x: int = 540) -> str:
    # Stay clear of the bottom gesture bar: a lower swipe opens Recents.
    y1, y2 = (800, 1400) if up else (1400, 800)
    transport._op("swipe", {"x1": x, "y1": y1, "x2": x, "y2": y2, "duration_ms": 350})
    time.sleep(0.6)
    return read_ui(transport)


def leave_draft(transport: Any) -> None:
    """Close a create sheet. Do not touch an offer that is already posted."""
    markers = (
        "vytvořit nabídku", "co prodáváte", "všechny kategorie",
        "z galerie", "titulní fotka", "zahodit", "neukládat",
        "vymazat lokalitu", "použít aktuální",
    )
    for _ in range(5):
        try:
            xml = read_ui(transport)
        except Exception:
            return
        low = screen(xml).lower()
        if not any(word in low for word in markers):
            return
        if not tap_word(transport, xml, ("zahodit", "neukládat", "neukladat")):
            tap_word(transport, xml, ("zavřít", "zavrit"), lowest=False)
        time.sleep(0.3)
        try:
            transport._op("keyevent", {"keycode": 4})
        except Exception:
            return
        time.sleep(0.3)


def harvest_url(xml: str) -> str:
    match = _URL.search(xml or "")
    return match.group(0).rstrip(".,)") if match else ""


def file_row(xml: str, name: str) -> dict[str, Any] | None:
    for node in nodes(xml):
        first = (node.get("text") or "").split("\n")[0].strip()
        if first == name and node.get("box") and "preview" not in (node.get("desc") or "").lower():
            return node
    return None


def _is_search_edit(node: dict[str, Any]) -> bool:
    return bool(
        node.get("box")
        and (node["cls"] in ("EditText", "AutoCompleteTextView") or "edit" in node["cls"].lower())
    )


def _scroll_for_file(
    transport: Any,
    xml: str,
    name: str,
    *,
    directions: tuple[bool, ...] = (False, True),
    limit: int = 8,
) -> str:
    for upward in directions:
        prev_items: tuple[str, ...] = ()
        for _ in range(limit):
            if file_row(xml, name):
                return xml
            cur_items = tuple(
                (n.get("text") or "").split("\n")[0].strip()
                for n in nodes(xml) if n.get("text")
            )
            if cur_items == prev_items:
                break
            prev_items = cur_items
            xml = scroll(transport, up=upward, x=540)
    return xml


def find_named_file(transport: Any, name: str) -> str:
    """Pick one pushed file. Scroll existing list first, then Images/Search."""
    xml = read_ui(transport)
    if file_row(xml, name):
        return xml
    has_images = any(
        (n.get("text") or "").split("\n")[0].strip().lower().endswith((".jpg", ".jpeg", ".png"))
        for n in nodes(xml)
    )
    if has_images:
        xml = _scroll_for_file(transport, xml, name, directions=(False,), limit=5)
        if file_row(xml, name):
            return xml
    elif tap_word(transport, xml, ("images", "obrázky", "obrazky"), lowest=False):
        time.sleep(1.0)
        xml = read_ui(transport)
        if file_row(xml, name):
            return xml
    if tap_word(transport, xml, ("search", "hledat", "vyhledat"), lowest=False):
        time.sleep(0.5)
        search_xml = read_ui(transport)
        edit = next((node for node in nodes(search_xml) if _is_search_edit(node)), None)
        if edit is not None:
            type_into(transport, edit["box"], name)
            for _ in range(3):
                time.sleep(0.9)
                cand_xml = read_ui(transport)
                if file_row(cand_xml, name):
                    return cand_xml
        transport._op("keyevent", {"keycode": 4})
        time.sleep(0.5)
        xml = read_ui(transport)
        if any(_is_search_edit(n) for n in nodes(xml)):
            transport._op("keyevent", {"keycode": 4})
            time.sleep(0.5)
            xml = read_ui(transport)
        if file_row(xml, name):
            return xml
    return _scroll_for_file(transport, xml, name, directions=(True, False), limit=8)


def offer_url(transport: Any, title: str, steps: list[str]) -> str:
    """Read the new offer URL from the profile or the share sheet."""
    words = [word.casefold() for word in re.split(r"\W+", title) if len(word) > 3][:4]
    found = harvest_url(read_ui(transport))
    if found:
        return found
    tap_word(transport, read_ui(transport), ("můj profil", "muj profil"), lowest=False)
    steps.append("opened Můj profil")
    time.sleep(1.5)
    for _ in range(5):
        xml = read_ui(transport)
        found = harvest_url(xml)
        if found:
            return found
        row = next((
            node for node in nodes(xml)
            if node.get("box") and node.get("click") and sum(word in blob(node) for word in words) >= 2
        ), None)
        if row is not None:
            tap(transport, row["box"])
            steps.append("opened offer")
            time.sleep(1.3)
            continue
        if tap_word(transport, xml, ("sdílet", "sdilet", "kopírovat", "kopirovat")):
            steps.append("opened share")
            time.sleep(1.0)
            continue
        scroll(transport)
    return ""
