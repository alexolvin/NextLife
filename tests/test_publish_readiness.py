"""Publish readiness: search-only shops stay out, and errors name the real cause."""

from types import SimpleNamespace

import pytest

from nextlife.connectors.base import CapabilityNotSupported, ConnectorError
from nextlife.core.config import load_config
from nextlife.services.annonce_browser import category_continue_path
from nextlife.services.bazos_android_publish import broker_platform, portal_label
from nextlife.services.category_gate import eligible_publish_keys, publish_blocked_message
from nextlife.services.marketplace_credentials import require_login_password, scrub


def _shop(key: str, **caps: object) -> SimpleNamespace:
    return SimpleNamespace(
        key=key,
        title=key,
        allowed_categories=None,
        filter_reason=None,
        rules_evidence=None,
        capabilities=dict(caps),
    )


def test_prepare_skips_new_offers_and_shops_without_post() -> None:
    config = SimpleNamespace(
        marketplaces={
            "zbozi_cz": _shop("zbozi_cz", search=True, post=False, new_offers=True),
            "kleinanzeigen_de": _shop("kleinanzeigen_de", search=True, post=False),
            "bazos_cz": _shop("bazos_cz", post=True),
        }
    )
    assert eligible_publish_keys(
        config, "electronics", ["zbozi_cz", "kleinanzeigen_de", "bazos_cz"]
    ) == ["bazos_cz"]


def test_blocked_messages_keep_zbozi_and_foreign_shops_closed() -> None:
    text, hint = publish_blocked_message("zbozi_cz", "Zboží.cz", {"new_offers": True, "post": False})
    assert "выключена" in text
    assert "не отправлялось" in hint
    olx, _ = publish_blocked_message("olx_pl", "OLX", {"post": False})
    assert "PESEL" in olx
    klein, _ = publish_blocked_message("kleinanzeigen_de", "Kleinanzeigen", {"post": False})
    assert "не отправлено" in klein
    wien, _ = publish_blocked_message("willhaben_at", "Willhaben", {"post": False})
    assert "чешский номер" in wien


def test_bazos_sk_leases_the_same_app_and_selects_the_sk_portal() -> None:
    assert broker_platform("bazos_sk") == "bazos_cz"
    assert broker_platform("bazos_cz") == "bazos_cz"
    assert portal_label("bazos_sk") == "Bazos.sk"
    assert portal_label("bazos_cz") == "Bazos.cz"


def test_annonce_category_link_uses_the_final_rubric() -> None:
    html = """
    <a class="final" href="/vytvorit-inzerat/vyber-kategorie/index$3594-continue.html?categoryId=491&amp;srl=1"
       data-name="Zvukové karty"><span>Zvukové karty</span></a>
    <a href="/vytvorit-inzerat/vyber-kategorie/index$3594-continue.html?categoryId=538&amp;srl=1"
       data-name="Počítače">Počítače</a>
    """
    assert category_continue_path(html, "pocitace/Zvukové karty").endswith("categoryId=491&srl=1")
    assert category_continue_path(html, "") == ""


def test_missing_browser_secret_names_the_keys_and_hides_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nextlife.services.marketplace_credentials.get_secrets", lambda: {})
    monkeypatch.setattr("nextlife.services.marketplace_credentials.lookup_env", lambda name: "")
    with pytest.raises(ConnectorError) as caught:
        require_login_password(("ANNONCE_CZ_LOGIN", "ANNONCE_CZ_EMAIL"), ("ANNONCE_CZ_PASSWORD",), "Annonce.cz")
    text = str(caught.value)
    assert "ANNONCE_CZ_LOGIN" in text
    assert "ANNONCE_CZ_PASSWORD" in text
    assert "secret-value" not in text
    assert scrub("login secret-value failed", ["secret-value"]) == "login <скрыто> failed"


def test_annonce_ad_link_is_an_ad_path_only() -> None:
    from nextlife.services.annonce_browser import _ad_link

    html = (
        '<a href="/vytvorit-inzerat/obsah/">form</a>'
        '<a href="/static/app.123456.js">js</a>'
        '<a href="https://www.annonce.cz/inzerat/987654/karta">ad</a>'
    )
    assert _ad_link(html, "https://www.annonce.cz/sprava/") == "https://www.annonce.cz/inzerat/987654/karta"
    assert _ad_link('<a href="/12345678">n</a>', "https://www.annonce.cz/") == ""


def test_bazos_title_match_robust_to_truncated_displayed_title() -> None:
    from nextlife.services.bazos_android_publish import (
        _bazos_search_queries,
        title_matches_ad,
    )

    # A candidate with appended words still matches.
    assert title_matches_ad("Creative Sound Blaster", "Creative Sound Blaster used")
    # An unrelated candidate does not.
    assert not title_matches_ad("Creative Sound Blaster", "Sound bar only")
    # Bazoš truncates the submitted title in search results (drops the
    # parenthetical tail) — the match must survive that.
    long_title = "Mobile Pre M-AUDIO (preamp / audio interface / zvuková karta / USB)"
    assert title_matches_ad(long_title, "Mobile Pre M-AUDIO")
    # The long title's parenthetical fragment must degrade into clean, shorter
    # queries Bazoš can actually search (the "(preamp" token alone returns 0 hits).
    queries = _bazos_search_queries(long_title)
    assert queries and "(" not in " ".join(queries)
    assert "mobile pre m-audio" in [q.casefold() for q in queries]


def test_find_published_bazos_url_falls_back_to_shorter_query(monkeypatch) -> None:
    import httpx

    import nextlife.services.bazos_android_publish as M

    html = (
        '<a href="/inzerat/999/in-audio.php"><img alt="thumb"></a>'
        '<a href="https://pc.bazos.cz/inzerat/999/in-audio.php">Mobile Pre M-AUDIO</a>'
    )

    class _Hit:
        status_code = 200
        text = html

    class _Miss:
        status_code = 200
        text = "<html><body>nic nenalezeno</body></html>"

    seen: list[str] = []

    def fake_get(url, **_kw):
        seen.append(url)
        return _Miss() if "preamp" in url else _Hit()

    monkeypatch.setattr(M.time, "sleep", lambda _s: None)
    monkeypatch.setattr(httpx, "get", fake_get)

    long_title = "Mobile Pre M-AUDIO (preamp / audio interface / zvuková karta / USB)"
    url = M._find_published_bazos_url(long_title, platform="bazos_cz")
    assert url == "https://pc.bazos.cz/inzerat/999/in-audio.php"
    # The 4-word query (with the parenthetical fragment) missed, so the shorter
    # clean query had to be tried before the ad was found.
    assert len(seen) >= 2


def test_facebook_live_publish_does_not_lease_or_return_a_create_url() -> None:
    from nextlife.connectors.facebook import FacebookMarketplaceConnector

    connector = FacebookMarketplaceConnector(load_config().marketplaces["facebook_marketplace"])
    with pytest.raises(ConnectorError) as caught:
        connector.publish({"title": "Karta", "description": "Text", "price": "10"}, dry_run=False)
    text = str(caught.value)
    assert "com.facebook.katana" in text
    assert "/create" not in text
    assert "не отправлено" in text


def test_vinted_live_publish_says_the_profile_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    from nextlife.connectors.vinted import VintedConnector

    monkeypatch.delenv("NEXTLIFE_PUBLISH_DRY_RUN", raising=False)
    connector = VintedConnector(load_config().marketplaces["vinted"])
    with pytest.raises(CapabilityNotSupported) as caught:
        connector.publish({"title": "Karta", "description": "Text", "price": "10"}, dry_run=False)
    text = str(caught.value)
    assert "fr.vinted" in text
    assert "live web publish not implemented" in text
