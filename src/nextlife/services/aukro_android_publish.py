"""Aukro.cz publish through the official Android TWA application (PhoneBroker).

Fills the complete "Nová nabídka" form (8 photos in NextLife order, title,
description, suggested category, Použité condition, Kup teď + 6% commission
price, 30 dní duration) without Cloudflare Turnstile blocks, then submits via
«Vystavit» and verifies the live listing URL via closed-loop probe.
"""

from __future__ import annotations

import logging
import re
import subprocess
import time
import urllib.request
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote

from nextlife.android.transport import make_phone_broker_transport
from nextlife.core.config import load_config
from nextlife.services.listings_reconcile import (
    check_url_is_live,
    fetch_marketplace_listing_feedback,
)

log = logging.getLogger("nextlife.aukro_android")


def _ocr_screen(image_path: Path) -> str:
    try:
        res = subprocess.run(["tesseract", str(image_path), "stdout"], capture_output=True, text=True, timeout=10)
        return res.stdout or ""
    except Exception as exc:
        log.warning("OCR failed: %s", exc)
        return ""


def _tsv_boxes(image_path: Path) -> list[dict[str, Any]]:
    try:
        res = subprocess.run(["tesseract", str(image_path), "stdout", "tsv"], capture_output=True, text=True, timeout=10)
        words: list[dict[str, Any]] = []
        for line in (res.stdout or "").splitlines():
            p = line.split("\t")
            if len(p) >= 12 and p[10] != "conf":
                w = p[11].strip()
                if w:
                    words.append({"text": w, "left": int(p[6]), "top": int(p[7]), "w": int(p[8]), "h": int(p[9]), "x": int(p[6]) + int(p[8]) // 2, "y": int(p[7]) + int(p[9]) // 2})
        return words
    except Exception as exc:
        log.warning("TSV parsing failed: %s", exc)
        return []


_CZ_FOLD = str.maketrans("áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ", "acdeeinorstuuyzACDEEINORSTUUYZ")


def _find_word(words: list[dict[str, Any]], pattern: str, min_y: int = 0, max_y: int = 2400) -> dict[str, Any] | None:
    pat = re.compile(pattern.translate(_CZ_FOLD), re.IGNORECASE)
    for w in words:
        if min_y <= w["y"] <= max_y and pat.search(w["text"].translate(_CZ_FOLD)):
            return w
    return None


def _snap(transport: Any, path: Path) -> list[dict[str, Any]]:
    transport.screenshot(path)
    return _tsv_boxes(path)


def _scroll_until(transport: Any, path: Path, pattern: str, max_swipes: int = 4) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    words = _snap(transport, path)
    hit = _find_word(words, pattern)
    for _ in range(max_swipes):
        if hit:
            return words, hit
        transport._op("swipe", {"x1": 540, "y1": 1640, "x2": 540, "y2": 1020, "duration_ms": 420})
        time.sleep(1.3)
        words = _snap(transport, path)
        hit = _find_word(words, pattern)
    return words, hit


def _blur_webview(transport: Any) -> None:
    # Top white app bar center between '<' (x=84) and '...' (x=998) never holds photos/inputs.
    transport._op("tap", {"x": 540, "y": 195})
    time.sleep(0.9)


_KEYEVENT_SPECIAL = {
    " ": 62, "\n": 66, "-": 69, ".": 56, ",": 55, "/": 76, "+": 81, "[": 71, "]": 72, "=": 70, ";": 74,
}
_SYM_FOLD = str.maketrans("•–−×()", "---x[]")


def _strip_prohibited_urls(text: str) -> str:
    """Aukro forbids external URLs in offer descriptions; keep filename reference without domain/scheme."""
    return re.sub(r"https?://\S+|www\.\S+", lambda m: m.group(0).rstrip(".,)").rsplit("/", 1)[-1] or "", text)


def prepare_aukro_description(description: str, max_len: int = 5000, *, ascii_fold: bool = True) -> str:
    """Prepare description preserving paragraph breaks and stripping links forbidden by Aukro."""
    text = (description or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    text = _strip_prohibited_urls(text)
    if ascii_fold:
        text = text.translate(_CZ_FOLD).translate(_SYM_FOLD)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[:max_len].strip()


def verify_aukro_description_complete(raw_desc: str, typed_desc: str, max_len: int) -> None:
    """Reject silently truncated descriptions or collapsed paragraphs before publishing."""
    src = _strip_prohibited_urls((raw_desc or "").replace("\r\n", "\n").replace("\r", "\n").strip())
    if len(src) <= max_len and len(typed_desc) < int(len(src) * 0.9):
        raise ValueError(f"Описание обрезано ({len(typed_desc)} из {len(src)} символов).")
    if "\n" in src and "\n" not in typed_desc:
        raise ValueError("В описании потеряны абзацы (переносы строк удалены).")
    if "\n\n" in src and "\n\n" not in typed_desc:
        raise ValueError("В описании потеряны абзацы (пустые строки между абзацами удалены).")


def _type_ascii_keyevents(transport: Any, value: str, *, preserve_newlines: bool = False) -> None:
    """Character entry via Android keyevents when WebView swallows ADBKeyBoard."""
    src = (value or "").replace("\r\n", "\n").replace("\r", "\n").translate(_CZ_FOLD).translate(_SYM_FOLD)
    clean = src.strip() if preserve_newlines else re.sub(r"\s+", " ", src).strip()
    for ch in clean:
        lc = ch.lower()
        if "a" <= lc <= "z":
            transport._op("keyevent", {"keycode": 29 + ord(lc) - ord("a")})
        elif "0" <= ch <= "9":
            transport._op("keyevent", {"keycode": 7 + int(ch)})
        elif ch in _KEYEVENT_SPECIAL:
            transport._op("keyevent", {"keycode": _KEYEVENT_SPECIAL[ch]})
        time.sleep(0.005 if preserve_newlines else 0.01)


def _type_webview_text(transport: Any, x: int, y: int, value: str, *, warmup: bool = False) -> None:
    transport._op("tap", {"x": x, "y": y})
    time.sleep(1.0)
    if warmup:
        # First _text call triggers Gboard -> ADBKeyBoard switch and may drop initial chars.
        transport._text("x")
        time.sleep(1.0)
        transport._op("keyevent", {"keycode": 67})
        time.sleep(0.5)
    if value:
        transport._text(value)
        time.sleep(1.0)


def _type_digits(transport: Any, x: int, y: int, digits: str) -> None:
    transport._op("tap", {"x": x, "y": y})
    time.sleep(0.8)
    for _ in range(6):
        transport._op("keyevent", {"keycode": 67})
        time.sleep(0.05)
    for ch in digits:
        if ch.isdigit():
            transport._op("keyevent", {"keycode": 7 + int(ch)})
            time.sleep(0.1)
    time.sleep(0.5)


def _photo_files(photo_paths: list[str] | None, item_code: str) -> list[Path]:
    files = [Path(p) for p in (photo_paths or []) if p]
    if not files and item_code:
        from nextlife.media.pipeline import display_photo_for_chain, logical_photo_chains
        from nextlife.storage.db import get_db_session
        from nextlife.storage.models import Item

        with get_db_session() as session:
            item = session.get(Item, item_code)
            if item:
                attrs = item.attrs or {}
                photo_order = attrs.get("photo_order") or []
                cover_id = attrs.get("cover_photo_id")
                chains = logical_photo_chains(session, item_code)
                if photo_order:
                    def rank(ch: Any) -> int:
                        ch_ids = {p.id for p in ch}
                        return next((idx for idx, pid in enumerate(photo_order) if pid in ch_ids), 999999)
                    chains.sort(key=rank)
                elif cover_id:
                    idx = next((i for i, ch in enumerate(chains) if any(p.id == cover_id for p in ch)), None)
                    if idx is not None and idx > 0:
                        chains.insert(0, chains.pop(idx))
                for chain in chains:
                    photo = display_photo_for_chain(chain)
                    if photo.role != "DEFECT" and photo.path and Path(photo.path).is_file():
                        files.append(Path(photo.path))
    return files[:8]


def _make_result(ok: bool, steps: list[str], errors: list[str], evidence: str, dry_run: bool, item_code: str, final_url: str = "", external_id: str = "", on_moderation: bool = False) -> dict[str, Any]:
    return {"ok": ok, "steps": steps, "errors": errors, "evidence_path": evidence, "final_url": final_url, "external_id": external_id, "on_moderation": on_moderation, "dry_run": dry_run, "channel": "android", "item_code": item_code, "timestamp": datetime.now(UTC).isoformat()}


def shorten_title_smart(title: str, max_len: int = 50) -> str:
    """Shorten title to <= max_len using LLM when available, falling back to word boundary."""
    clean = re.sub(r"\s+", " ", re.sub(r"[()/]+", " ", title or "")).strip()
    if len(clean) <= max_len:
        return clean
    try:
        from nextlife.services.llm_filter import call_llm, get_llm_config, is_llm_configured
        llm = get_llm_config()
        if is_llm_configured(llm):
            prompt = f"Сократи заголовок товара до максимум {max_len} символов для размещения на Aukro. Сохрани бренд, модель и тип товара. Исходный: {clean}\nСокращённый:"
            res = call_llm(llm.get("endpoint", ""), llm.get("api_key", ""), llm.get("model", ""), prompt, llm.get("provider", "")).strip().strip('"').strip("'")
            res = re.sub(r"\s+", " ", re.sub(r"[()/]+", " ", res)).strip()
            if res and len(res) <= max_len:
                return res
    except Exception as exc:
        log.warning("LLM title shortening failed, using word-boundary fallback: %s", exc)
    cut = clean[:max_len]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0].rstrip(" ,.-")
    return cut or clean[:max_len]


def _prepare_price(price: str, category: str) -> str:
    raw_price_text = re.sub(r"[^\d.,-]", "", str(price or "").replace(",", "."))
    try:
        base_price = Decimal(raw_price_text) if raw_price_text else Decimal("0")
    except Exception:
        base_price = Decimal("0")
    if base_price <= 0:
        return ""
    from nextlife.services.pricing import calculate_marketplace_price
    adj = calculate_marketplace_price(base_price, "aukro_cz", category)
    final_price = adj if adj > base_price else base_price
    return str(int(round(float(final_price))))


def _prepare_aukro_offer_texts(title: str, price: str, category: str) -> tuple[str, str]:
    """Aukro title/price preparation shared by publish and moderation re-poll."""
    cfg = load_config()
    aukro_caps = getattr(cfg.marketplaces.get("aukro_cz"), "capabilities", {}) or {}
    max_title_len = int(aukro_caps.get("max_title_len", 50))
    return shorten_title_smart(title, max_len=max_title_len), _prepare_price(price, category)


def find_aukro_live_offer(title: str, expected_price: str = "", max_retries: int = 10) -> tuple[str, str]:
    norm_title = re.sub(r"[^a-z0-9]+", " ", (title or "").translate(_CZ_FOLD).lower()).strip()
    tokens = [w for w in norm_title.split() if len(w) >= 2]
    long_tokens = [w for w in tokens if len(w) >= 3] or tokens
    url = f"https://aukro.cz/vysledky-vyhledavani?text={quote(norm_title)}"  # allow-hardcode
    exp_dec = Decimal(expected_price) if expected_price and expected_price.isdigit() else None
    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0 Safari/537.36"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                if resp.status == 200:
                    html = resp.read().decode("utf-8", errors="ignore")
                    seen: set[str] = set()
                    for path, item_id in re.findall(r'href="(/[a-zA-Z0-9_-]+-([0-9]{9,11}))"', html):
                        if item_id in seen:
                            continue
                        seen.add(item_id)
                        if long_tokens and not all(w in path.lower() for w in long_tokens):
                            continue
                        live_url = f"https://aukro.cz{path}"  # allow-hardcode
                        fb = fetch_marketplace_listing_feedback(live_url, "aukro_cz")
                        if not fb.get("is_live"):
                            continue
                        fb_title = re.sub(r"[^a-z0-9]+", " ", str(fb.get("title") or "").translate(_CZ_FOLD).lower()).strip()
                        if norm_title and fb_title != norm_title:
                            continue
                        if exp_dec is not None and fb.get("price") is not None:
                            if abs(Decimal(str(fb["price"])) - exp_dec) > Decimal("1"):
                                continue
                        return live_url, item_id
        except Exception as exc:
            log.warning("Aukro search attempt %d failed: %s", attempt, exc)
        time.sleep(3.0)
    return "", ""


def find_aukro_live_offer_for_listing(title: str, price: str, category: str) -> tuple[str, str]:
    """Re-poll probe for a moderated offer (фаза 2 §2.2): the same index search
    as the publish probe, with the publish-path title/price preparation."""
    short_title, clean_price = _prepare_aukro_offer_texts(title, price, category)
    return find_aukro_live_offer(short_title, expected_price=clean_price)


def _attach_photos(transport: Any, ev: Path, code: str, files: list[Path], w_form: list[dict[str, Any]], steps: list[str]) -> None:
    if not files:
        return
    if _find_word(w_form, r"^Smazat$"):
        s_del = _find_word(w_form, r"^Smazat$")
        transport._op("tap", {"x": s_del["x"], "y": s_del["y"]})
        time.sleep(1.5)
        w_form = _snap(transport, ev / f"{code}_02_form.png")
    fotky = _find_word(w_form, r"fotk")
    f_x, f_y = (fotky["x"], fotky["y"]) if fotky else (567, 629)
    try:
        transport.push_media([Path(f) for f in files[:8]])
        steps.append(f"photos pushed: {len(files[:8])}")
        time.sleep(1.5)
        w_pick: list[dict[str, Any]] = []
        picker_ready = False
        for attempt in range(2):
            if attempt > 0:
                transport.open_app()
                time.sleep(3.0)
                w_rec = _snap(transport, ev / f"{code}_02_form.png")
                if _find_word(w_rec, r"^Prodat$"):
                    pr = _find_word(w_rec, r"^Prodat$")
                    transport._op("tap", {"x": pr["x"], "y": pr["y"]})
                    time.sleep(3.0)
                    w_rec = _snap(transport, ev / f"{code}_02_form.png")
                if _find_word(w_rec, r"vyplnili|navstevy"):
                    rz = _find_word(w_rec, r"^znovu$") or _find_word(w_rec, r"diky")
                    if rz:
                        transport._op("tap", {"x": rz["x"], "y": rz["y"]})
                        time.sleep(1.8)
                        w_rec = _snap(transport, ev / f"{code}_02_form.png")
                f_hit = _find_word(w_rec, r"fotk")
                if f_hit:
                    f_x, f_y = f_hit["x"], f_hit["y"]
            transport._op("tap", {"x": f_x, "y": f_y})
            time.sleep(2.0)
            w_dlg = _snap(transport, ev / f"{code}_photo_dialog.png")
            vyb = _find_word(w_dlg, r"fotogalerie|vybrat")
            if vyb:
                transport._op("tap", {"x": vyb["x"], "y": vyb["y"]})
                time.sleep(3.5)
            w_pick = _snap(transport, ev / f"{code}_photo_picker.png")
            if _find_word(w_pick, r"nahrat|chcete") and _find_word(w_pick, r"fotogalerie|vybrat"):
                vyb2 = _find_word(w_pick, r"fotogalerie|vybrat")
                transport._op("tap", {"x": vyb2["x"], "y": vyb2["y"]})
                time.sleep(3.5)
                w_pick = _snap(transport, ev / f"{code}_photo_picker.png")
            on_home = bool(_find_word(w_pick, r"Cleaner|File|Google|Search|Reply|Forward"))
            still_aukro = bool(_find_word(w_pick, r"nahrat|chcete|Nazev|Popis|Prodat"))
            on_picker = bool(_find_word(w_pick, r"fotky|alba|nedavne|photos|collections|albums|recent|pridat|vybrat|^add$"))
            if not on_home and (on_picker or not still_aukro):
                picker_ready = True
                break
        if not picker_ready:
            log.warning("Photo picker did not open cleanly (screen left Aukro or stayed on sheet)")
            return
        tiles = [(179, 1115), (540, 1115), (901, 1115), (179, 1476), (540, 1476), (901, 1476), (179, 1837), (540, 1837)]
        for tx, ty in tiles[:len(files)]:
            transport._op("tap", {"x": tx, "y": ty})
            time.sleep(0.35)
        w_pick_sel = _snap(transport, ev / f"{code}_photo_selected.png")
        done_btn = _find_word(w_pick_sel, r"pridat|hotovo|done|^add$", min_y=1950)
        transport._op("tap", {"x": done_btn["x"] if done_btn else 903, "y": done_btn["y"] if done_btn else 2191})
        time.sleep(3.5)
        steps.append(f"attached {len(files[:8])} photos from gallery")
    except Exception as exc:
        log.warning("photo upload step warning: %s", exc)


def _select_category(transport: Any, ev: Path, code: str, category: str, steps: list[str]) -> None:
    w_mid, zar = _scroll_until(transport, ev / f"{code}_03_cat.png", r"Za[rřf]azen|nabidky", max_swipes=7)
    if zar and zar["y"] > 1700:
        transport._op("swipe", {"x1": 540, "y1": 1620, "x2": 540, "y2": 950, "duration_ms": 400})
        time.sleep(1.2)
        w_mid = _snap(transport, ev / f"{code}_03_cat.png")
        zar = _find_word(w_mid, r"Za[rřf]azen|nabidky")
    if zar and _find_word(w_mid, r"Zmenit", min_y=zar["y"], max_y=zar["y"] + 420):
        steps.append("category already selected")
        return
    tail_words = [re.escape(w) for w in re.split(r"[\s/,]+", category.split("/")[-1]) if len(w) > 3]
    target_y = None
    if zar:
        for pat in tail_words:
            m = _find_word(w_mid, pat, min_y=zar["y"] + 80, max_y=2100)
            if m:
                target_y = m["y"]
                break
        if target_y is None and not _find_word(w_mid, r"^Vyberte$", min_y=zar["y"], max_y=zar["y"] + 350):
            target_y = zar["y"] + 195
    if target_y is not None:
        transport._op("tap", {"x": 145, "y": target_y})
        time.sleep(2.5)
        w_after = _snap(transport, ev / f"{code}_03_after_cat.png")
        if _find_word(w_after, r"^Zvolte$", max_y=500) and not _find_word(w_after, r"Doplnte"):
            sub = next((_find_word(w_after, p, min_y=550, max_y=1800) for p in tail_words if _find_word(w_after, p, min_y=550, max_y=1800)), None)
            transport._op("tap", {"x": 300, "y": sub["y"] if sub else 725})
            time.sleep(2.0)
        steps.append("selected suggested category")


def _select_condition(transport: Any, ev: Path, code: str, steps: list[str]) -> None:
    w_cond, stav = _scroll_until(transport, ev / f"{code}_03_stav.png", r"^Stav$", max_swipes=4)
    if not stav:
        return
    if stav["y"] > 1850:
        transport._op("swipe", {"x1": 540, "y1": 1600, "x2": 540, "y2": 1100, "duration_ms": 400})
        time.sleep(1.2)
        w_cond = _snap(transport, ev / f"{code}_03_stav.png")
        stav = _find_word(w_cond, r"^Stav$")
        if not stav:
            return
    if _find_word(w_cond, r"zbozi", min_y=stav["y"] - 45, max_y=stav["y"] + 45):
        tap_y = stav["y"]
    else:
        vyb = _find_word(w_cond, r"Vyberte|hodnotu", min_y=stav["y"] + 20, max_y=stav["y"] + 300)
        tap_y = vyb["y"] if vyb else stav["y"] + 195
    transport._op("tap", {"x": 400, "y": tap_y})
    time.sleep(1.8)
    w_dlg = _snap(transport, ev / f"{code}_03_stav_dlg.png")
    pou = _find_word(w_dlg, r"Pouzit")
    if not pou:
        return
    transport._op("tap", {"x": pou["x"], "y": pou["y"]})
    time.sleep(1.5)
    steps.append("item condition set to Použité")


def _configure_sales_and_duration(transport: Any, ev: Path, code: str, clean_price: str, steps: list[str]) -> tuple[dict[str, Any] | None, str, bool, bool]:
    w_sales, nast = _scroll_until(transport, ev / f"{code}_04_sales.png", r"^Nastaven", max_swipes=5)
    if nast and nast["y"] > 1650:
        transport._op("swipe", {"x1": 540, "y1": 1600, "x2": 540, "y2": 950, "duration_ms": 400})
        time.sleep(1.2)
        w_sales = _snap(transport, ev / f"{code}_04_sales.png")
        nast = _find_word(w_sales, r"^Nastaven")
    poc = _find_word(w_sales, r"Pocate", min_y=nast["y"] if nast else 0)
    kup = _find_word(w_sales, r"^Kup$", min_y=nast["y"] if nast else 0, max_y=(nast["y"] + 420) if nast else 2000)
    if nast and poc:
        steps.append("selecting Kup teď tab")
        transport._op("tap", {"x": 780, "y": (nast["y"] + poc["y"]) // 2})
        time.sleep(1.8)
    elif nast and kup:
        steps.append("selecting Kup teď tab")
        transport._op("tap", {"x": kup["x"] + 30, "y": kup["y"]})
        time.sleep(1.8)
    elif nast and not _find_word(w_sales, r"^Cena$", min_y=nast["y"], max_y=nast["y"] + 450):
        steps.append("selecting Kup teď tab")
        transport._op("tap", {"x": 780, "y": nast["y"] + 180})
        time.sleep(1.8)

    w_price = _snap(transport, ev / f"{code}_05_price.png")
    cena = next((w for w in w_price if w["text"] == "Cena" and not _find_word(w_price, r"Pocate", min_y=w["y"] - 40, max_y=w["y"] + 40)), None)
    if not cena:
        w_price, cena = _scroll_until(transport, ev / f"{code}_05_price.png", r"^Cena$", max_swipes=3)
        if cena and _find_word(w_price, r"Pocate", min_y=cena["y"] - 40, max_y=cena["y"] + 40):
            cena = None
    price_ok = bool(cena)
    _type_digits(transport, 540, cena["y"] if cena else 1350, clean_price)
    steps.append(f"price entered: {clean_price} CZK")
    _blur_webview(transport)

    duration_done, vystavit_box = False, None
    evidence_path = str(ev / f"{code}_05_price.png")
    for idx in range(1, 11):
        w_chk = _snap(transport, ev / f"{code}_06_scroll_{idx}.png")
        if idx == 1 and price_ok and not _find_word(w_chk, rf"\b{re.escape(clean_price)}\b"):
            price_ok = bool(_find_word(w_price, rf"\b{re.escape(clean_price)}\b") or not _find_word(w_chk, r"Pocate"))
        if not duration_done:
            delka = _find_word(w_chk, r"Delka|trvan")
            if not delka:
                dalsi = _find_word(w_chk, r"Dalsi")
                if dalsi:
                    transport._op("tap", {"x": dalsi["x"], "y": dalsi["y"]})
                    time.sleep(1.3)
                    w_chk = _snap(transport, ev / f"{code}_06_scroll_{idx}.png")
                    delka = _find_word(w_chk, r"Delka|trvan")
            if delka:
                steps.append("configuring listing duration to 30 days (1 month)")
                transport._op("tap", {"x": 850, "y": delka["y"]})
                time.sleep(1.8)
                w_dur = _snap(transport, ev / f"{code}_06_duration_picker.png")
                opt_30 = _find_word(w_dur, r"^30$") or _find_word(w_dur, r"30\s*dn|mesic")
                if opt_30:
                    transport._op("tap", {"x": 250, "y": opt_30["y"]})
                    time.sleep(1.5)
                    steps.append("duration set to 30 dní (1 month)")
                    duration_done = True
                else:
                    _blur_webview(transport)
        vyst = _find_word(w_chk, r"^Vystavit$")
        if vyst:
            vystavit_box = vyst
            evidence_path = str(ev / f"{code}_06_scroll_{idx}.png")
            steps.append(f"reached Vystavit button at step {idx}")
            break
        y2 = 820 if duration_done else 1000
        transport._op("swipe", {"x1": 540, "y1": 1680, "x2": 540, "y2": y2, "duration_ms": 420})
        time.sleep(1.3)
    return vystavit_box, evidence_path, price_ok, duration_done


def aukro_android_publish_listing(
    *, title: str, description: str, price: str, category: str = "", dry_run: bool = False, item_code: str = "", photo_paths: list[str] | None = None, evidence_dir: Path | None = None
) -> dict[str, Any]:
    """Publish an offer on Aukro.cz with Kup teď (Buy Now) via Android PhoneBroker."""
    steps: list[str] = []
    errors: list[str] = []
    cfg = load_config()
    aukro_caps = getattr(cfg.marketplaces.get("aukro_cz"), "capabilities", {}) or {}
    max_body_len = int(aukro_caps.get("max_body_len", 5000))
    short_title, clean_price = _prepare_aukro_offer_texts(title, price, category)
    if not short_title or not description.strip() or not clean_price:
        return _make_result(False, steps, ["Не заполнены обязательные поля: заголовок, описание или цена."], "", dry_run, item_code)

    full_desc = prepare_aukro_description(description, max_len=max_body_len, ascii_fold=False)
    keyevent_desc = prepare_aukro_description(description, max_len=max_body_len, ascii_fold=True)
    verify_aukro_description_complete(description, full_desc, max_body_len)
    verify_aukro_description_complete(description, keyevent_desc, max_body_len)

    files = _photo_files(photo_paths, item_code)
    transport = make_phone_broker_transport(cfg.app.android_bridge.phone_broker)
    transport.lease_max_duration_s = 600
    ev = evidence_dir or Path(".agent/reports/screenshots/aukro_publish")
    ev.mkdir(parents=True, exist_ok=True)
    evidence_path = ""

    try:
        transport.begin("aukro_cz", "interactive")
        transport.open_app()
        time.sleep(3.0)
        w_init = _snap(transport, ev / f"{item_code}_01_init.png")
        if _find_word(w_init, r"^Prodat$") or _find_word(w_init, r"Dom[uů]|Kategorie|V[ií]tejte|Po[cč][ií]ta"):
            prodat = _find_word(w_init, r"^Prodat$")
            steps.append("navigating to Prodat tab")
            transport._op("tap", {"x": prodat["x"] if prodat else 540, "y": prodat["y"] if prodat else 2210})
            time.sleep(3.0)

        w_form = _snap(transport, ev / f"{item_code}_02_form.png")
        if _find_word(w_form, r"vyplnili|n[aá]v[sš]t[eě]vy"):
            btn = _find_word(w_form, r"^znovu$") or _find_word(w_form, r"d[ií]ky")
            transport._op("tap", {"x": btn["x"] if btn else 373, "y": btn["y"] if btn else 554})
            time.sleep(1.8)
            w_form = _snap(transport, ev / f"{item_code}_02_form.png")
            steps.append("reset draft banner")

        _attach_photos(transport, ev, item_code, files, w_form, steps)

        w_text, naz = _scroll_until(transport, ev / f"{item_code}_02_text.png", r"^N[aá]zev$", max_swipes=2)
        if not naz and files:
            errors.append("После выбора фото форма Aukro («Název») не найдена на экране. Устранение: проверьте скриншоты фотогалереи.")
            return _make_result(False, steps, errors, str(ev / f"{item_code}_02_text.png"), dry_run, item_code)
        if naz:
            transport._op("tap", {"x": 400, "y": naz["y"] + 45})
            time.sleep(0.8)
            _type_ascii_keyevents(transport, short_title)
            _blur_webview(transport)
            w_chk_title = _snap(transport, ev / f"{item_code}_02_nazev_check.png")
            steps.append("filled Název")
            naz_cur = _find_word(w_chk_title, r"^N[aá]zev$")
            if _find_word(w_chk_title, r"minim[aá]ln[ií]|vypln[eě]n[eé]", min_y=naz_cur["y"] if naz_cur else 0, max_y=(naz_cur["y"] + 250) if naz_cur else 1400) and naz_cur:
                transport._op("tap", {"x": 400, "y": naz_cur["y"] + 45})
                time.sleep(0.8)
                _type_ascii_keyevents(transport, short_title)
                _blur_webview(transport)

        w_pop_scr, pop = _scroll_until(transport, ev / f"{item_code}_02_popis.png", r"^Popis$", max_swipes=2)
        if pop:
            _type_webview_text(transport, 400, pop["y"] + 65, full_desc, warmup=False)
            _blur_webview(transport)
            w_chk_pop = _snap(transport, ev / f"{item_code}_02_popis_check.png")
            pop_cur = _find_word(w_chk_pop, r"^Popis$")
            desc_words = [re.escape(w) for w in keyevent_desc.split() if len(w) > 4][:2]
            if pop_cur and desc_words and not any(_find_word(w_chk_pop, p, min_y=pop_cur["y"], max_y=pop_cur["y"] + 420) for p in desc_words):
                transport._op("tap", {"x": 400, "y": pop_cur["y"] + 65})
                time.sleep(0.8)
                _type_ascii_keyevents(transport, keyevent_desc, preserve_newlines=True)
                time.sleep(0.4)
                w_tail = _snap(transport, ev / f"{item_code}_02_popis_tail.png")
                tail_words = [re.escape(w) for w in keyevent_desc.split() if w.isalpha() and len(w) > 4][-2:]
                if tail_words and not any(_find_word(w_tail, p) for p in tail_words):
                    errors.append("Описание в поле «Popis» ввелось не полностью (не видна концовка текста). Публикация остановлена для защиты от обрезки.")
                    return _make_result(False, steps, errors, str(ev / f"{item_code}_02_popis_tail.png"), dry_run, item_code)
                _blur_webview(transport)
                w_chk_pop = _snap(transport, ev / f"{item_code}_02_popis_check.png")
                pop_cur = _find_word(w_chk_pop, r"^Popis$")
            if pop_cur and _find_word(w_chk_pop, r"vyplnene|povinne|odkazy|internetove", min_y=pop_cur["y"], max_y=pop_cur["y"] + 1600):
                errors.append("Поле «Popis» на форме Aukro отклонено или не заполнено (ссылки/пустое поле). Устранение: проверьте скриншот.")
                return _make_result(False, steps, errors, str(ev / f"{item_code}_02_popis_check.png"), dry_run, item_code)
            steps.append(f"filled Popis ({len(keyevent_desc)} chars, multiline)")

        _select_category(transport, ev, item_code, category, steps)
        _select_condition(transport, ev, item_code, steps)
        vystavit_box, evidence_path, price_ok, duration_done = _configure_sales_and_duration(transport, ev, item_code, clean_price, steps)

        if dry_run:
            if not vystavit_box or not price_ok:
                errors.append(f"Неполная форма Kup teď (price_ok={price_ok}, duration_done={duration_done}, vystavit={bool(vystavit_box)}).")
                return _make_result(False, steps, errors, evidence_path, dry_run, item_code)
            steps.append("dry_run completed: Kup teď form verified without submitting")
            return _make_result(True, steps, [], evidence_path, dry_run, item_code)
        if not vystavit_box:
            errors.append("На форме Aukro не найдена кнопка «Vystavit». Объявление не отправлено. Устранение: проверьте экран черновика и прокрутку.")
            return _make_result(False, steps, errors, evidence_path, dry_run, item_code)

        steps.append("submitting offer via «Vystavit»")
        transport._op("tap", {"x": vystavit_box["x"], "y": vystavit_box["y"]})
        time.sleep(8.0)
        s_final = ev / f"{item_code}_07_submitted.png"
        transport.screenshot(s_final)
        evidence_path = str(s_final)
        final_ocr = _ocr_screen(s_final)

        if any(w in final_ocr.lower() for w in ["vyplňte", "vyplnte", "chyba", "povinné", "povinne", "vyberte"]):
            err_line = next((line for line in final_ocr.splitlines() if any(w in line.lower() for w in ["vyplňte", "chyba", "povinné", "vyberte"])), final_ocr[:200])
            errors.append(f"Ошибка валидации формы Aukro: {err_line.strip()}. Устранение: проверьте обязательные поля на скриншоте.")
            return _make_result(False, steps, errors, evidence_path, dry_run, item_code)

        # Aukro accepted the offer but moderates it before going live: the
        # screen shows «Nabídka bude během chvíle dostupná» (prod fbc450cd —
        # moderation lasted ~3.5 h). Liveness confirmation moves to the
        # re-poll job chain (фаза 2 §2.2), not to this 30 s probe.
        final_low = " ".join(final_ocr.lower().translate(_CZ_FOLD).split())
        if re.search(r"nabidka bude.{0,40}dostupna", final_low):
            mod_id = re.search(r"\b(7\d{9}|6\d{9})\b", final_ocr)
            steps.append("moderation banner «Nabídka bude ... dostupná» on submitted screen")
            return _make_result(
                True,
                steps,
                [],
                evidence_path,
                dry_run,
                item_code,
                external_id=mod_id.group(1) if mod_id else "",
                on_moderation=True,
            )

        final_url, external_id = "", ""
        id_match = re.search(r"\b(7\d{9}|6\d{9})\b", final_ocr)
        if id_match:
            external_id = id_match.group(1)
            candidate_url = f"https://aukro.cz/item-{external_id}"  # allow-hardcode
            if check_url_is_live(candidate_url):
                final_url = candidate_url
                steps.append(f"offer ID found on screen: {external_id}")
        if not final_url:
            steps.append("probing Aukro live listings for published offer")
            time.sleep(3.0)
            live_url, live_id = find_aukro_live_offer(short_title, expected_price=clean_price)
            if live_url:
                final_url, external_id = live_url, live_id
                steps.append(f"found live offer URL: {final_url}")
        if not final_url and external_id:
            candidate_url = f"https://aukro.cz/item-{external_id}"  # allow-hardcode
            if check_url_is_live(candidate_url):
                final_url = candidate_url
        if not final_url:
            errors.append("Кнопка «Vystavit» в Aukro нажата, но подтверждённая ссылка на новое объявление не найдена. Оно не отмечено опубликованным. Устранение: откройте «Prodávám» в приложении Aukro и проверьте, создалось ли объявление.")
            return _make_result(False, steps, errors, evidence_path, dry_run, item_code)

        steps.append("offer publication confirmed")
        return _make_result(True, steps, [], evidence_path, dry_run, item_code, final_url=final_url, external_id=external_id)
    except Exception as exc:
        log.exception("Error in aukro_android_publish_listing: %s", exc)
        msg = str(exc)
        if "unknown platform" in msg.lower():
            errors.append("PhoneBroker ответил 422 Unknown platform: aukro_cz. В /health площадки aukro_cz нет (пакет cz.aukro.twa не привязан). Объявление не отправлялось. Устранение: зарегистрируйте площадку aukro_cz на пакет cz.aukro.twa в PhoneBroker и перезапустите службу.")
        else:
            errors.append(msg)
        return _make_result(False, steps, errors, evidence_path, dry_run, item_code)
    finally:
        try:
            transport.end()
        except Exception:
            pass
