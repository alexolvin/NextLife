"""Annonce.cz publish through the site's own form.

Login was checked on 2026-11-30: POST username/password to
``/uzivatel/prihlaseni/index$28-login.html`` sets ``annonceLoginMarkUId``
and the header shows «Odhlášení». The category link
``index$3594-continue.html?categoryId=…`` opens the ad form only with the
category page as Referer. The content form posts to
``/vytvorit-inzerat/obsah-inzeratu/index$3594-continue.html``.
A payment step is not confirmed. Credentials are never put in the result.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from nextlife.connectors.base import ConnectorError, PublishResult
from nextlife.core.secrets import lookup_env
from nextlife.services.llm_filter import get_secrets
from nextlife.services.localize import fit_title
from nextlife.services.marketplace_credentials import require_login_password, scrub

_LOGIN_URL = "https://www.annonce.cz/uzivatel/prihlaseni/"  # allow-hardcode
_LOGIN_POST = "https://www.annonce.cz/uzivatel/prihlaseni/index$28-login.html"  # allow-hardcode
_CATEGORY_URL = "https://www.annonce.cz/vytvorit-inzerat/vyber-kategorie/"  # allow-hardcode
_FOLD = str.maketrans("áčďéěíňóřšťúůýžäöü", "acdeeinorstuuyzaou")


def _fold(text: str) -> str:
    return (text or "").casefold().translate(_FOLD)


def _fit(text: str, limit: int) -> str:
    """Trim to a hard character limit on a word boundary (Annonce caps title/text)."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.-(")


def category_continue_path(html: str, category: str) -> str:
    """Href of the final category whose name matches the last path segment."""
    tail = _fold((category or "").replace("\\", "/").split("/")[-1].strip())
    if not tail:
        return ""
    best = ""
    best_score = -1
    for match in re.finditer(r"<a\b([^>]*)>(.*?)</a>", html, re.I | re.S):
        attrs = match.group(1)
        href_m = re.search(r'href="([^"]+)"', attrs)
        name_m = re.search(r'data-name="([^"]*)"', attrs)
        if not href_m or "continue.html" not in href_m.group(1):
            continue
        label = unescape(name_m.group(1) if name_m else re.sub(r"<[^>]+>", "", match.group(2)))
        if _fold(label) != tail and tail not in _fold(label):
            continue
        score = 2 if "final" in attrs else 1
        if score > best_score:
            best_score = score
            best = unescape(href_m.group(1))
    return best


def _title_of(html: str) -> str:
    match = re.search(r"<title>(.*?)</title>", html, re.I | re.S)
    return re.sub(r"\s+", " ", match.group(1)).strip()[:160] if match else ""


def _excerpt(html: str, secrets: list[str]) -> str:
    text = re.sub(r"<script\b[^>]*>.*?</script>", " ", html, flags=re.I | re.S)
    text = re.sub(r"<style\b[^>]*>.*?</style>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return scrub(text[:420], secrets)


def _photos(item_code: str) -> tuple[list[Path], str]:
    if not item_code:
        return [], "код лота не передан"
    try:
        from nextlife.media.pipeline import display_photo_for_chain, logical_photo_chains
        from nextlife.storage.db import get_db_session

        with get_db_session() as session:
            files: list[Path] = []
            for chain in logical_photo_chains(session, item_code)[:8]:
                photo = display_photo_for_chain(chain)
                path = Path(photo.path) if getattr(photo, "path", None) else None
                if path and path.is_file():
                    files.append(path)
            return files, ""
    except Exception as exc:
        return [], f"{type(exc).__name__}: {exc}"


def _content_form(html: str) -> tuple[str, list[tuple[str, str]]]:
    match = re.search(
        r'<form\b[^>]*action="([^"]*obsah-inzeratu[^"]*)"[^>]*>(.*?)</form>',
        html,
        re.I | re.S,
    )
    if not match:
        return "", []
    fields: list[tuple[str, str]] = []
    for tag in re.finditer(r"<input\b([^>]*)>", match.group(2), re.I):
        attrs = tag.group(1)
        name_m = re.search(r'name="([^"]+)"', attrs)
        if not name_m:
            continue
        type_m = re.search(r'type="([^"]+)"', attrs)
        kind = (type_m.group(1) if type_m else "text").lower()
        if kind in {"submit", "button", "file", "checkbox", "radio"}:
            continue
        value_m = re.search(r'value="([^"]*)"', attrs)
        fields.append((name_m.group(1), unescape(value_m.group(1)) if value_m else ""))
    return unescape(match.group(1)), fields


def _ad_link(html: str, page_url: str) -> str:
    """Only an Annonce ad path counts. A wizard URL or a numbered asset does not."""
    for href in re.findall(r'href="([^"]+)"', html):
        raw = unescape(href)
        full = urljoin(page_url, raw)
        low = full.lower()
        if "annonce.cz" not in low or "vytvorit-inzerat" in low or "prihlaseni" in low:
            continue
        if any(part in low for part in (".css", ".js", ".png", ".jpg", ".svg", "/static/", "/assets/")):
            continue
        if "/inzerat/" in low:
            return full
    return ""


def _button_text(html: str) -> list[str]:
    found = []
    for raw in re.findall(r"<button\b[^>]*>(.*?)</button>", html, re.I | re.S):
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", raw)).strip()
        if text and text not in found:
            found.append(text)
    return found


def _submit_upsell(session, html: str, page_url: str) -> str:
    """Submit the 'zvyhodneni' (upsell) form with continue=true and return the ad link.

    After the content form, annonce.cz shows a paid-upgrades page whose form
    (id="upsell-form") is submitted with the button name `continue` set to
    `true`. For a free ad this creates the listing and lands on a
    'dekujeme' (thank-you) page that carries the ad link. No payment is made.
    """
    match = re.search(
        r'(<form\b[^>]*id="upsell-form"[^>]*>)(.*?)</form>', html, re.I | re.S
    )
    if not match:
        return ""
    action_m = re.search(r'action="([^"]+)"', match.group(1), re.I)
    if not action_m:
        return ""
    action = unescape(action_m.group(1))
    fields: dict[str, str] = {}
    for tag in re.finditer(r"<input\b([^>]*)>", match.group(2), re.I):
        attrs = tag.group(1)
        name_m = re.search(r'name="([^"]+)"', attrs)
        value_m = re.search(r'value="([^"]*)"', attrs)
        if name_m:
            fields.setdefault(name_m.group(1), unescape(value_m.group(1)) if value_m else "")
    fields["continue"] = "true"
    from curl_cffi.curl import CurlMime

    mp = CurlMime()
    for key, value in fields.items():
        mp.addpart(name=key, data=str(value))
    posted = session.post(
        urljoin(page_url, action),
        multipart=mp,
        impersonate="chrome120",
        timeout=50,
        headers={"Referer": page_url},
        allow_redirects=True,
    )
    return _ad_link(posted.text, str(posted.url))


def _format_czk_price(raw_price: Any) -> str:
    """Parse CZK price safely as positive integer string without dot-stripping."""
    text = re.sub(r"[^\d.,-]", "", str(raw_price or "").replace(",", "."))
    if not text:
        return ""
    try:
        val = Decimal(text)
    except InvalidOperation:
        return ""
    if val <= 0:
        return ""
    return str(int(val.quantize(Decimal("1"))))


def _extract_annonce_live_price(html: str) -> int | None:
    """Read live integer CZK price from an Annonce ad page."""
    m_spec = re.search(r'"minPrice"\s*:\s*(\d+(?:\.\d+)?)', html)
    if m_spec:
        return int(round(float(m_spec.group(1))))
    m_sticker = re.search(r'<strong[^>]*class="[^"]*(?:mini-)?sticker[^"]*"[^>]*>(?:\s*<span[^>]*>)?\s*([\d\s\xa0]+)\s*Kč', html, re.I)
    if m_sticker:
        digits = re.sub(r"[\s\xa0]+", "", m_sticker.group(1))
        if digits.isdigit():
            return int(digits)
    return None


def _credentials() -> tuple[str, str]:
    return require_login_password(
        ("ANNONCE_CZ_LOGIN", "ANNONCE_CZ_EMAIL"),
        ("ANNONCE_CZ_PASSWORD",),
        "Annonce.cz",
    )


def _login_session(login: str, password: str) -> tuple[Any, list[str]]:
    secrets = [login, password]
    try:
        from curl_cffi import requests
    except Exception as exc:
        raise ConnectorError(
            f"Annonce.cz: нет библиотеки curl_cffi ({type(exc).__name__}). "
            "Устранение: установите curl_cffi в окружение службы."
        ) from exc
    session = requests.Session()
    session.post(
        _LOGIN_POST,
        data={"username": login, "password": password},
        impersonate="chrome120",
        timeout=30,
        headers={"Referer": _LOGIN_URL, "Origin": "https://www.annonce.cz"},  # allow-hardcode
        allow_redirects=True,
    )
    home = session.get("https://www.annonce.cz/sprava-inzeratu/", impersonate="chrome120", timeout=30)  # allow-hardcode
    if "Odhlášení" not in home.text and "Odhlaseni" not in home.text:
        raise ConnectorError(
            "Annonce.cz: авторизация не прошла — после входа нет «Odhlášení», сессия не открыта. "
            f"Страница: {home.url}. Заголовок: {_title_of(home.text)}. "
            f"Фрагмент: {_excerpt(home.text, secrets)}. "
            "Устранение: откройте https://www.annonce.cz/uzivatel/prihlaseni/ и проверьте логин."  # allow-hardcode
        )
    return session, secrets


def _storno_href_for_ad(html: str, external_id: str) -> str:
    """Find stornoAd href in /uzivatel/moje-inzeraty/ matching external_id or numeric articleId."""
    key = (external_id or "").strip().rstrip("/").rsplit("/", 1)[-1]
    id_m = re.search(r"-(\d{6,})-", key)
    art_id = id_m.group(1) if id_m else (key if key.isdigit() else "")
    block = html
    if art_id and f'id="ad{art_id}"' in html:
        start = html.find(f'id="ad{art_id}"')
        end = html.find('<div class="issue-list', start)
        block = html[start : end if end > start else start + 6000]
    elif key:
        idx = html.find(key)
        if idx < 0:
            return ""
        end = html.find('<div class="issue-list', idx)
        block = html[idx : end if end > idx else idx + 6000]
    m_storno = re.search(r'<a\b[^>]*class="[^"]*ad-storno-btn[^"]*"[^>]*href="([^"]+)"', block, re.I)
    if not m_storno:
        m_storno = re.search(r'href="([^"]*stornoAd[^"]*)"', block, re.I)
    return unescape(m_storno.group(1)) if m_storno else ""


def _storno_on_session(session: Any, external_id: str) -> bool:
    my_url = "https://www.annonce.cz/uzivatel/moje-inzeraty/"  # allow-hardcode
    page = session.get(my_url, impersonate="chrome120", timeout=30)
    href = _storno_href_for_ad(page.text, external_id)
    if not href:
        return True
    storno_res = session.get(urljoin(my_url, href), impersonate="chrome120", timeout=30, headers={"Referer": my_url}, allow_redirects=True)
    if "stornoAd" in storno_res.url or "potvr" in storno_res.text.lower():
        form_m = re.search(r'<form\b[^>]*action="([^"]*)"[^>]*>(.*?)</form>', storno_res.text, re.I | re.S)
        if form_m:
            fields: dict[str, str] = {}
            for tag in re.finditer(r"<input\b([^>]*)>", form_m.group(2), re.I):
                attrs = tag.group(1)
                nm = re.search(r'name="([^"]+)"', attrs)
                if nm:
                    vm = re.search(r'value="([^"]*)"', attrs)
                    fields[nm.group(1)] = unescape(vm.group(1)) if vm else ""
            session.post(urljoin(str(storno_res.url), unescape(form_m.group(1))), data=fields, impersonate="chrome120", timeout=30, headers={"Referer": str(storno_res.url)}, allow_redirects=True)
    check = session.get(my_url, impersonate="chrome120", timeout=30)
    if _storno_href_for_ad(check.text, external_id):
        raise ConnectorError("Annonce.cz: кнопка снятия вызвана, но объявление осталось в «Moje inzeráty».")
    return True


def unpublish_annonce(external_id: str) -> bool:
    """Remove an Annonce.cz listing via /uzivatel/moje-inzeraty/ stornoAd link."""
    if not (external_id or "").strip():
        raise ConnectorError("Annonce.cz: не указан идентификатор объявления для снятия.")
    login, password = _credentials()
    session, _secrets = _login_session(login, password)
    return _storno_on_session(session, external_id)


def publish_annonce(lot_data: dict[str, Any]) -> PublishResult:
    """Log in, choose the category, post the content form. Do not pay."""
    login, password = _credentials()
    title = str(lot_data.get("title") or "").strip()
    description = str(lot_data.get("description") or "").strip()
    price = _format_czk_price(lot_data.get("price"))
    category = str(lot_data.get("category") or "")
    if not title or not description or not price:
        raise ConnectorError(
            "Annonce.cz: не заполнены заголовок, текст или цена. Объявление не отправлено. "
            "Устранение: заполните все три поля. В цене должна быть положительная цифра."
        )
    session, secrets = _login_session(login, password)
    catalog = session.get(_CATEGORY_URL, impersonate="chrome120", timeout=30)
    m_force = re.search(r'href="([^"]*forceinit[^"]*)"', catalog.text, re.I)
    if m_force and "data-name=" not in catalog.text:
        catalog = session.get(urljoin(str(catalog.url), unescape(m_force.group(1))), impersonate="chrome120", timeout=30, headers={"Referer": str(catalog.url)}, allow_redirects=True)
    path = category_continue_path(catalog.text, category)
    if not path:
        names = re.findall(r'data-name="([^"]+)"', catalog.text)
        sample = ", ".join(unescape(name) for name in names[:12]) or "пусто"
        raise ConnectorError(
            f"Annonce.cz: категория «{category or '—'}» не найдена на странице выбора. "
            f"Примеры: {sample}. Объявление не отправлено. "
            "Устранение: укажите точное название рубрики с сайта, последнее звено пути."
        )
    form_page = session.get(urljoin(_CATEGORY_URL, path), impersonate="chrome120", timeout=30, headers={"Referer": _CATEGORY_URL}, allow_redirects=True)
    action, fields = _content_form(form_page.text)
    if not action or not any(name == "title_inet" for name, _ in fields):
        raise ConnectorError(
            "Annonce.cz: после выбора категории нет формы с полем title_inet. "
            f"Адрес: {form_page.url}. Заголовок: {_title_of(form_page.text)}. "
            f"Кнопки: {', '.join(_button_text(form_page.text)) or 'нет'}. Объявление не отправлено. "
            "Устранение: категория должна открывать «Obsah inzerátu», а не возвращать к списку рубрик."
        )
    data = dict(fields)
    data["title_inet"] = fit_title(title, 40, "cs")
    data["text"] = _fit(description, 500)
    data["article_price_from"] = price
    data["article_state_id_1"] = "822"
    data.setdefault("stat", "1493")
    if "@" in login:
        data["email"] = login
    psc = str(lot_data.get("psc") or lookup_env("ANNOUNCE_CZ_PSC") or get_secrets().get("SELLER_PSC") or "14800").replace(" ", "")
    data["psc"] = psc[:6]
    photos, photo_error = _photos(str(lot_data.get("item_code") or ""))
    if photo_error or not photos:
        raise ConnectorError(
            "Annonce.cz: фото не приложены, форма не отправлена. "
            + (f"Причина: {photo_error}. " if photo_error else "У лота нет файлов снимков. ")
            + "Устранение: проверьте фотографии лота. Объявление без них не создаётся."
        )
    from curl_cffi.curl import CurlMime
    mp = CurlMime()
    for _k, _v in data.items():
        mp.addpart(name=_k, data=str(_v))
    for path_obj in photos:
        mp.addpart(name="new_photo", filename=path_obj.name, content_type="application/octet-stream", local_path=str(path_obj))
    posted = session.post(urljoin(form_page.url, action), multipart=mp, impersonate="chrome120", timeout=40, headers={"Referer": form_page.url}, allow_redirects=True)
    link = _ad_link(posted.text, str(posted.url))
    if not link:
        link = _submit_upsell(session, posted.text, str(posted.url))
    if not link or "vytvorit-inzerat" in link:
        raise ConnectorError(
            "Annonce.cz: форма отправлена, ссылки на объявление в ответе нет. "
            f"Адрес: {posted.url}. Заголовок: {_title_of(posted.text)}. "
            f"Кнопки: {', '.join(_button_text(posted.text)) or 'нет'}. "
            f"Фрагмент: {_excerpt(posted.text, secrets)}. Объявление не отмечено опубликованным. "
            "Устранение: откройте «Správa inzerátů» и проверьте, не остался ли черновик."
        )
    ad_page = session.get(link, impersonate="chrome120", timeout=30)
    live_price = _extract_annonce_live_price(ad_page.text)
    if live_price is not None and live_price != int(price):
        try:
            _storno_on_session(session, link)
        except Exception:
            pass
        raise ConnectorError(
            f"Annonce.cz: площадка опубликовала цену {live_price} Kč вместо {price} Kč ({link}). "
            "Объявление не принято во избежание ошибки цены."
        )
    return PublishResult(
        external_id=link.rstrip("/").rsplit("/", 1)[-1][:80],
        external_url=link,
        evidence={"connector": "annonce_cz_browser", "ts": datetime.now(UTC).isoformat(), "category": category, "price_czk": int(price), "live_price_czk": live_price},
    )
