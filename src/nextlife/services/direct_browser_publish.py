"""Browser publish for Bazar.cz, Hyperinzerce.cz and eBay.

Selectors were read from the live pages on 2026-11-30:
Bazar login is ``/moje/prihlaseni.aspx`` (the old ``/prihlaseni`` is a 404)
with ``login_nick`` and ``login_heslo``. Hyperinzerce login is the header
popup ``a.js-log-in`` with ``Email`` and ``Password``, not a ``/prihlaseni``
page. ``www.ebay.cz`` does not resolve; the sign-in host is signin.ebay.com.
Nothing here returns a fake listing URL. Passwords are scrubbed from errors.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nextlife.connectors.base import ConnectorError, PublishResult
from nextlife.services.marketplace_credentials import require_login_password, scrub

_CHROME = "/usr/bin/google-chrome"
_ARGS = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]


def _fail(text: str) -> None:
    raise ConnectorError(text)


def _digits(value: Any) -> str:
    """Integer CZK price. A Decimal/float such as 799.00 must render as '799' —
    digit-stripping '799.00' yields '79900' (a 100x error) and '799.0' yields
    '7990'. CZK has no subunit, so only the integer part is the marketplace price."""
    try:
        return str(int(round(float(str(value).replace(",", ".")))))
    except (ValueError, TypeError):
        return re.sub(r"\D", "", str(value or ""))


def _page_facts(page: Any, secrets: list[str]) -> str:
    try:
        title = page.title()
    except Exception:
        title = ""
    try:
        body = page.locator("body").inner_text(timeout=3000)
    except Exception as exc:
        body = f"{type(exc).__name__}"
    body = re.sub(r"\s+", " ", body).strip()[:400]
    return scrub(f"Адрес: {page.url}. Заголовок: {title}. Текст: {body}", secrets)


def _controls(page: Any) -> str:
    try:
        rows = page.locator("input, textarea, select, button").evaluate_all(
            """els => els.slice(0, 25).map(e => {
                const r = e.getBoundingClientRect();
                if (r.width < 2 || r.height < 2) return '';
                const name = e.getAttribute('name') || e.id || '';
                const type = e.getAttribute('type') || e.tagName.toLowerCase();
                const label = (e.getAttribute('placeholder') || e.innerText || '').trim().slice(0, 30);
                return type + ':' + name + ':' + label;
            }).filter(Boolean)"""
        )
    except Exception as exc:
        return type(exc).__name__
    return ", ".join(str(row).replace("\n", " ") for row in rows[:12]) or "пусто"


def _launch():
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    browser = pw.chromium.launch(headless=True, executable_path=_CHROME, args=_ARGS)
    page = browser.new_page()
    page.set_default_timeout(25000)
    return pw, browser, page


def _result(url: str, connector: str) -> PublishResult:
    return PublishResult(
        external_id=url.rstrip("/").rsplit("/", 1)[-1][:80] or connector,
        external_url=url,
        evidence={"connector": connector, "ts": datetime.now(UTC).isoformat()},
    )


def _visible(locator: Any) -> bool:
    try:
        return bool(locator.count() and locator.first.is_visible())
    except Exception:
        return False


def _listing_link(page: Any, host: str) -> str:
    """A concrete public ad URL. A form/edit page or the site root is not an ad.

    Public ad URLs (e.g. Bazar ``/xad123-…aspx`` or ``/inzerat/123…``) are
    preferred over manage pages that only carry ``?id=`` (e.g. Bazar's
    ``editovat-inzerat.aspx?id=123``), which require a logged-in session.
    """
    try:
        hrefs = page.locator("a[href]").evaluate_all("els => els.slice(0, 200).map(e => e.href)")
    except Exception:
        return ""
    strong: list[str] = []
    weak: list[str] = []
    for href in hrefs:
        low = str(href).lower()
        if host not in low:
            continue
        if any(bad in low for bad in ("vlozit", "prihlaseni", "registrace", "new-ad", "login", "search", "editovat")):
            continue
        if re.search(r"/xad\d+", low) or re.search(r"/(inzerat|inzerce|nabidka|detail)/\d", low):
            strong.append(str(href))
        elif re.search(r"[?&](id|ad|inzerat)=\d{4,}", low):
            weak.append(str(href))
    return (strong or weak or [""])[0]


def _listing_id(url: str) -> str:
    match = re.search(r"(?:xad|id=|/inzerat/|/)(\d{6,})", str(url or ""))
    return match.group(1) if match else ""


def _cat_norm(text: str) -> str:
    text = unicodedata.normalize("NFD", (text or "").casefold())
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


# Non-category rows inside the Bazar picker that must never be chosen.
_BAZAR_CAT_SKIP = {
    "zpet na hlavni kategorie",
    "nelze zvolit kategorie",
    "zvolte kategorie",
    "dalsi nastaveni inzeratu",
    "vsechny kategorie",
    "vschky kategorie",
    "vsechny podkategorie",
    "vschky podkategorie",
}


def _bazar_cat_score(label: str, target: str) -> int:
    label_tokens = set(_cat_norm(label).split())
    target_norm = _cat_norm(target)
    if not label_tokens:
        return 0
    label_norm = " ".join(sorted(label_tokens))
    score = 0
    if label_norm in target_norm or target_norm in label_norm:
        score += 5
    score += 2 * len(label_tokens & set(target_norm.split()))
    return score


def _bazar_pick_category(labels: list[str], segments: list[str]) -> str:
    """Best-matching picker row for this level, or '' when nothing fits."""
    best, best_score = "", 0
    for segment in segments:
        for label in labels:
            score = _bazar_cat_score(label, segment)
            if score > best_score:
                best_score, best = score, label
    return best if best_score >= 2 else ""


def _select_bazar_category(page: Any, category: str, secrets: list[str]) -> tuple[str, str]:
    """Drive Bazar.cz's cascading category modal to the target leaf.

    The form's category is a multi-level AJAX picker: clicking «Zvolte kategorii»
    lists the top rubrics; each row's ``onclick`` sets ``_hid_kategorie1`` and
    posts back, re-rendering the same modal with that rubric's sub-rubrics.
    Selecting the final leaf fills ``_hid_idKatFinal``. The panel is closed with
    the (hidden) ``_btn_kategorieClose`` submit, which preserves the selection —
    the header ✕ would reset ``_hid_idKatFinal`` to 0.
    Returns ``(final_id, visible_path)``.
    """
    open_btn = page.locator("#obsah_ajax_bazar_kategorie__btn_vyberKategorii1")
    if open_btn.count() == 0:
        _fail(
            "Bazar.cz: на форме нет ссылки «Zvolte kategorii». Объявление не отправлено. "
            + _page_facts(page, secrets)
            + " Устранение: форма vlozit-inzerat.aspx могла измениться."
        )
    segments = [s.strip() for s in re.split(r"[/\\]", category or "") if s.strip()] or [category.strip()]
    open_btn.first.click()
    try:
        page.wait_for_selector(".ramec_ajaxKategorie a", timeout=10000)
    except Exception:
        _fail(
            "Bazar.cz: окно выбора категории не открылось. Объявление не отправлено. "
            + _page_facts(page, secrets)
            + " Устранение: проверьте, что после входа доступен раздел добавления."
        )
    final_id = "0"
    last_options: list[str] = []
    for _level in range(5):
        labels = page.evaluate(
            "Array.from(document.querySelectorAll('.ramec_ajaxKategorie a'))"
            ".map(a => (a.textContent||'').trim()).filter(Boolean)"
        )
        labels = [lab for lab in labels if _cat_norm(lab) not in _BAZAR_CAT_SKIP]
        last_options = labels
        if not labels:
            break
        chosen = _bazar_pick_category(labels, segments)
        if not chosen:
            _fail(
                f"Bazar.cz: в ветке категорий не найдена рубрика для «{category}». "
                f"Доступно: {', '.join(labels[:12]) or 'пусто'}. "
                "Кнопка отправки не нажималась, объявление не создано. "
                "Устранение: уточните категорию lota так, чтобы её звенья совпадали с деревом Bazar.cz."
            )
        page.evaluate(
            "t => { const a = Array.from(document.querySelectorAll('.ramec_ajaxKategorie a'))"
            ".find(x => (x.textContent||'').trim() === t); if (a) a.click(); }",
            chosen,
        )
        page.wait_for_timeout(2800)
        final_id = page.locator(
            "input[name='ctl00$obsah$ajax_bazar_kategorie$_hid_idKatFinal']"
        ).input_value() or "0"
        if final_id not in {"", "0"}:
            break
    if final_id in {"", "0"}:
        _fail(
            f"Bazar.cz: категория не выбрана (скрытый id остаётся 0). Цель: «{category}». "
            f"Последний уровень: {', '.join(last_options[:12]) or 'пусто'}. "
            "Кнопка отправки не нажималась, объявление не создано."
        )
    try:
        page.evaluate(
            "document.getElementById('obsah_ajax_bazar_kategorie__btn_kategorieClose').click()"
        )
        page.wait_for_timeout(2500)
    except Exception:
        pass
    try:
        path = page.locator(
            "textarea[name='ctl00$obsah$ajax_bazar_kategorie$_txtBox_kategorie1']"
        ).input_value()
    except Exception:
        path = ""
    return final_id, path


def _lot_photo_paths(item_code: str) -> list[str]:
    """Up to 8 displayable photo files for a lot, resolved from the media pipeline."""
    if not item_code:
        return []
    try:
        from nextlife.media.pipeline import display_photo_for_chain, logical_photo_chains
        from nextlife.storage.db import get_db_session

        with get_db_session() as session:
            files: list[str] = []
            for chain in logical_photo_chains(session, item_code)[:8]:
                photo = display_photo_for_chain(chain)
                path = Path(photo.path) if getattr(photo, "path", None) else None
                if path and path.is_file():
                    files.append(str(path))
            return files
    except Exception:
        return []


def _set_bazar_location(page: Any, psc: str, secrets: list[str]) -> str:
    """Resolve the item location through the PSČ/Město autocomplete.

    The field is a jQuery UI autocomplete: typing a PSČ (e.g. ``148 00``) opens
    ``ul.ui-autocomplete``; clicking a row fills ``_HID_PSC_ID`` and the label.
    A bare keystroke or Enter (which submits the form) is not enough.
    """
    psc = (psc or "").strip()
    field = page.locator("input[name='ctl00$obsah$_TB_PSC']")
    if not psc or field.count() == 0:
        _fail(
            "Bazar.cz: не задано место размещения (PSČ). Объявление не отправлено. "
            "Устранение: задайте SELLER_PSC в настройках продавца."
            if not psc
            else "Bazar.cz: на форме нет поля PSČ/Město. " + _page_facts(page, secrets)
        )
    field.click()
    field.fill("")
    field.press_sequentially(psc, delay=120)
    try:
        page.wait_for_selector("ul.ui-autocomplete li", timeout=8000, state="visible")
    except Exception:
        _fail(
            f"Bazar.cz: PSČ «{psc}» не найдено в автодополнении мест. "
            "Кнопка отправки не нажималась, объявление не создано. "
            "Устранение: проверьте SELLER_PSC (формат «148 00»)."
        )
    page.locator("ul.ui-autocomplete li").first.click()
    page.wait_for_timeout(2500)
    psc_id = page.locator("input[name='ctl00$obsah$_HID_PSC_ID']").input_value() or ""
    if psc_id in {"", "0"}:
        _fail(
            f"Bazar.cz: место не подтвердилось после выбора PSČ «{psc}» "
            "(скрытый id остался 0). Объявление не отправлено. "
            "Устранение: откройте форму вручную и выберите место из подсказки."
        )
    return psc_id


def _upload_bazar_photos(page: Any, item_code: str, secrets: list[str]) -> int:
    """Attach the lot photos to the ``myfile[]`` input (Bazar requires at least one)."""
    files = _lot_photo_paths(item_code)
    if not files:
        _fail(
            "Bazar.cz: у лота нет фотографий, форма не отправлена. "
            "Устранение: загрузите фото лота (минимум одно)."
        )
    up = page.locator("input[name='myfile[]']")
    if up.count() == 0:
        _fail("Bazar.cz: нет поля загрузки фотографий. " + _page_facts(page, secrets))
    up.first.set_input_files(files)
    page.wait_for_timeout(3500)
    return len(files)


def publish_bazar(lot_data: dict[str, Any]) -> PublishResult:
    """Log in, drive the cascading category picker, fill the fields, submit."""
    login, password = require_login_password(
        ("BAZAR_CZ_LOGIN", "BAZAR_CZ_EMAIL"),
        ("BAZAR_CZ_PASSWORD",),
        "Bazar.cz",
    )
    secrets = [login, password]
    title = str(lot_data.get("title") or "").strip()
    description = str(lot_data.get("description") or "").strip()
    price = _digits(lot_data.get("price"))
    if not title or not description or not price:
        _fail("Bazar.cz: не заполнены заголовок, текст или цена. Объявление не отправлено.")
    pw = browser = None
    try:
        pw, browser, page = _launch()
        page.goto("https://www.bazar.cz/moje/prihlaseni.aspx", wait_until="domcontentloaded", timeout=45000)  # allow-hardcode
        page.locator("input[name='ctl00$obsah$login$login_nick']").fill(login)
        page.locator("input[name='ctl00$obsah$login$login_heslo']").fill(password)
        page.locator("input[name='ctl00$obsah$login$ctl00']").click()
        page.wait_for_timeout(1500)
        password_left = page.locator("input[name='ctl00$obsah$login$login_heslo']")
        if password_left.count() and password_left.first.is_visible():
            _fail(
                "Bazar.cz: после кнопки входа форма пароля всё ещё на странице. "
                + _page_facts(page, secrets)
                + " Объявление не отправлено. Устранение: проверьте BAZAR_CZ_LOGIN и BAZAR_CZ_PASSWORD. "
                "Старый адрес /prihlaseni отдаёт 404, вход здесь: /moje/prihlaseni.aspx."
            )
        page.goto("https://www.bazar.cz/inzeraty/vlozit-inzerat.aspx", wait_until="domcontentloaded", timeout=45000)  # allow-hardcode
        page.wait_for_timeout(2000)
        category = str(lot_data.get("category") or "").strip()
        if not category:
            _fail(
                "Bazar.cz: не указана категория лота. Объявление не отправлено. "
                "Устранение: задайте категорию для bazar_cz в настройках лота."
            )
        category_id, chosen_path = _select_bazar_category(page, category, secrets)
        from nextlife.services.settings_store import get_secrets

        psc = str(lot_data.get("psc") or get_secrets().get("SELLER_PSC") or "").strip()
        _set_bazar_location(page, psc, secrets)
        item_code = str(lot_data.get("item_code") or "")
        _upload_bazar_photos(page, item_code, secrets)
        title_box = page.locator("input[name='ctl00$obsah$_txt_nadpisInzeratu']")
        if title_box.count() == 0:
            _fail(
                "Bazar.cz: на странице добавления нет поля заголовка. "
                + _page_facts(page, secrets)
                + f" Поля: {_controls(page)}. Объявление не отправлено."
            )
        title_box.fill(title[:80])
        page.locator("textarea[name='ctl00$obsah$_txt_textInzeratu']").fill(description[:4000])
        page.locator("input[name='ctl00$obsah$_txt_cena']").fill(price)
        submit = page.locator("input[type=submit], button").filter(
            has_text=re.compile("dokončit|dokoncit|vložit inzerát|vlozit inzerat", re.I)
        )
        if submit.count() == 0:
            _fail(
                "Bazar.cz: категория выбрана ("
                + chosen_path
                + "), поля заполнены, но нет кнопки «Dokončit a vložit inzerát». Объявление не отправлено. "
                + f"Поля: {_controls(page)}."
            )
        submit.first.click()
        page.wait_for_timeout(3500)
        url = _listing_link(page, "bazar.cz")
        if not url:
            _fail(
                "Bazar.cz: форма отправлена, ссылки на объявление нет. "
                + _page_facts(page, secrets)
                + " Объявление не отмечено опубликованным. "
                "Устранение: откройте свои объявления на Bazar.cz и проверьте, не создалось ли оно."
            )
        result = _result(url, "bazar_cz_browser")
        if _listing_id(url):
            result = replace(result, external_id=_listing_id(url))
        result.evidence["category_id"] = category_id
        result.evidence["category_path"] = chosen_path
        return result
    except ConnectorError:
        raise
    except Exception as exc:
        _fail(
            "Bazar.cz: браузер остановился с ошибкой "
            + scrub(f"{type(exc).__name__}: {exc}", secrets)[:500]
            + " Объявление не отправлено. Устранение: откройте /moje/prihlaseni.aspx вручную и сверьте поля."
        )
    finally:
        if browser is not None:
            browser.close()
        if pw is not None:
            pw.stop()
    raise ConnectorError("Bazar.cz: публикация не вернула результат. Объявление не отправлено.")


def publish_hyperinzerce(lot_data: dict[str, Any]) -> PublishResult:
    """Log in through the header popup. Submit only when title and price fields exist."""
    login, password = require_login_password(
        ("HYPERINZERCE_CZ_LOGIN", "HYPERINZERCE_CZ_EMAIL"),
        ("HYPERINZERCE_CZ_PASSWORD",),
        "Hyperinzerce.cz",
    )
    secrets = [login, password]
    title = str(lot_data.get("title") or "").strip()
    description = str(lot_data.get("description") or "").strip()
    price = _digits(lot_data.get("price"))
    if not title or not description or not price:
        _fail("Hyperinzerce.cz: не заполнены заголовок, текст или цена. Объявление не отправлено.")
    pw = browser = None
    try:
        pw, browser, page = _launch()
        page.goto("https://hyperinzerce.cz/", wait_until="domcontentloaded", timeout=45000)  # allow-hardcode
        page.locator("a.js-log-in").first.click()
        page.wait_for_timeout(800)
        popup = page.locator("#js-popup-container")
        popup.locator("input[name='Email']").fill(login)
        popup.locator("input[name='Password']").fill(password)
        popup.locator("button, input[type=submit]").filter(has_text=re.compile("Přihlásit", re.I)).first.click()
        page.wait_for_timeout(1500)
        password_left = popup.locator("input[name='Password']")
        if password_left.count() and password_left.first.is_visible():
            site_err = page.evaluate(
                """() => {
                    const el = document.querySelector('#js-popup-container .js-user-form-errors, #js-popup-container .o-flash-message--error');
                    return el ? (el.textContent || '').trim() : '';
                }"""
            ) or ""
            _fail(
                "Hyperinzerce.cz: окно входа не закрылось"
                + (f" — {site_err}" if site_err else "")
                + ". Объявление не отправлено. Устранение: проверьте HYPERINZERCE_CZ_LOGIN и пароль; "
                "если аккаунт заблокирован администраторами — разблокируйте его через поддержку площадки "
                "или используйте другой аккаунт, затем «Повторить попытку»."
            )
        page.locator("a.c-header__add-button").first.click()
        page.wait_for_timeout(1200)
        named = _controls(page)
        title_box = page.locator(
            "input[name*='nadpis' i], input[name*='title' i], input[name*='nazev' i], input[placeholder*='Nadpis' i]"
        )
        price_box = page.locator("input[name*='cena' i], input[name*='price' i], input[placeholder*='Cena' i]")
        text_box = page.locator("textarea")
        if title_box.count() == 0 or price_box.count() == 0 or text_box.count() == 0:
            _fail(
                "Hyperinzerce.cz: вход выполнен, но форма объявления не показала заголовок, текст и цену. "
                f"Поля на экране: {named}. {_page_facts(page, secrets)} "
                "Кнопка публикации не нажималась. "
                "Устранение: «Přidat inzerát» открывает окно #new-ad. Нужны имена его полей с этой страницы."
            )
        title_box.first.fill(title[:80])
        text_box.first.fill(description[:4000])
        price_box.first.fill(price)
        submit = page.locator("button, input[type=submit]").filter(
            has_text=re.compile("přidat|vložit|odeslat|publikovat|zveřejnit", re.I)
        )
        if submit.count() == 0:
            _fail(
                "Hyperinzerce.cz: поля заполнены, кнопки отправки нет. Объявление не отправлено. "
                f"Поля: {named}."
            )
        submit.first.click()
        page.wait_for_timeout(2000)
        url = _listing_link(page, "hyperinzerce.cz")
        if not url:
            _fail(
                "Hyperinzerce.cz: после кнопки нет ссылки на объявление. "
                + _page_facts(page, secrets)
                + " Объявление не отмечено опубликованным. "
                "Устранение: откройте свои объявления и проверьте, не остался ли черновик."
            )
        return _result(url, "hyperinzerce_cz_browser")
    except ConnectorError:
        raise
    except Exception as exc:
        _fail(
            "Hyperinzerce.cz: браузер остановился с ошибкой "
            + scrub(f"{type(exc).__name__}: {exc}", secrets)[:500]
            + " Объявление не отправлено."
        )
    finally:
        if browser is not None:
            browser.close()
        if pw is not None:
            pw.stop()
    raise ConnectorError("Hyperinzerce.cz: публикация не вернула результат. Объявление не отправлено.")


def publish_ebay(lot_data: dict[str, Any]) -> PublishResult:
    """Open eBay sign-in. Do not send the password to an error page, and do not invent an item URL."""
    login, password = require_login_password(
        ("EBAY_CZ_LOGIN", "EBAY_EMAIL"),
        ("EBAY_CZ_PASSWORD",),
        "eBay",
    )
    secrets = [login, password]
    pw = browser = None
    try:
        pw, browser, page = _launch()
        page.goto("https://signin.ebay.com/signin/", wait_until="domcontentloaded", timeout=45000)  # allow-hardcode
        page.wait_for_timeout(1500)
        title = (page.title() or "").lower()
        password_box = page.locator("input[type=password], input#passwd")
        blocked = "error page" in title or not _visible(password_box)
        if blocked:
            page.goto("https://www.ebay.com/signin/", wait_until="domcontentloaded", timeout=45000)  # allow-hardcode
            page.wait_for_timeout(1500)
            title = (page.title() or "").lower()
            password_box = page.locator("input[type=password], input#passwd")
            blocked = "error page" in title or not _visible(password_box)
        if blocked:
            _fail(
                "eBay: страница входа не открылась, пароль не вводился. "
                + _page_facts(page, secrets)
                + " Сайта www.ebay.cz нет (имя не резолвится). Вход ожидался на signin.ebay.com. "
                "Объявление не отправлено. "
                "Устранение: откройте вход в обычном браузере с этого компьютера. "
                "Пока автоматический Chrome получает страницу ошибки, публиковать нельзя."
            )
        user_box = page.locator("input[name='userid'], input#userid, input[type=email]").first
        user_box.fill(login)
        if not _visible(page.locator("input[type=password], input#passwd")):
            page.locator("button#signin-continue-btn, button[type=submit]").first.click()
            page.wait_for_timeout(1500)
        page.locator("input[type=password], input#passwd").first.fill(password)
        page.locator("button#sgnBt, button[type=submit]").first.click()
        page.wait_for_timeout(2000)
        if _visible(page.locator("input[type=password], input#passwd")):
            _fail(
                "eBay: пароль не принят или вход ждёт дополнительную проверку. "
                + _page_facts(page, secrets)
                + " Объявление не отправлено. Устранение: пройдите проверку в обычном браузере."
            )
        page.goto("https://www.ebay.com/sl/sell", wait_until="domcontentloaded", timeout=45000)  # allow-hardcode
        _fail(
            "eBay: вход прошёл, форма продажи не заполняется этим коннектором. "
            + _page_facts(page, secrets)
            + f" Поля: {_controls(page)}. Объявление не отправлено. "
            "Устранение: мастер продажи eBay многошаговый. Нужны поля этого экрана, заглушка не используется."
        )
    except ConnectorError:
        raise
    except Exception as exc:
        _fail(
            "eBay: браузер остановился с ошибкой "
            + scrub(f"{type(exc).__name__}: {exc}", secrets)[:500]
            + " Объявление не отправлено. Пароль в текст не входит."
        )
    finally:
        if browser is not None:
            browser.close()
        if pw is not None:
            pw.stop()
    raise ConnectorError("eBay: публикация не вернула результат. Объявление не отправлено.")
