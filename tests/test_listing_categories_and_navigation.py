"""Unit and integration tests for listing category auto-inference, options, and navigation back to stock item.

Rule K-1: Module must strictly be <= 400 lines.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from nextlife.api.main import create_app
from nextlife.services.listing_categories import (
    get_listing_category_options,
    get_marketplace_category_choice,
    infer_item_category,
)


def test_infer_item_category_keyword_matching():
    # GPU
    assert infer_item_category("Sapphire AMD Radeon RX 7900 XTX 24GB Nitro+") == "gpu"
    assert infer_item_category("Palit GeForce RTX 4080 GamingPro") == "gpu"
    assert infer_item_category("Видеокарта Gigabyte GTX 1660") == "gpu"

    # Laptops
    assert infer_item_category("Lenovo ThinkPad X1 Carbon Gen 9") == "laptops"
    assert infer_item_category("Apple MacBook Air 13 M2") == "laptops"
    assert infer_item_category("Ноутбук ASUS Zenbook 14") == "laptops"

    # Smartphones
    assert infer_item_category("Apple iPhone 15 Pro 128GB") == "smartphones"
    assert infer_item_category("Samsung Galaxy S24 Ultra") == "smartphones"
    assert infer_item_category("Смартфон Xiaomi Redmi Note 13") == "smartphones"

    # Photo
    assert infer_item_category("Canon EOS R6 body") == "photo"
    assert infer_item_category("Объектив Sony FE 24-70mm F2.8 GM") == "photo"

    # Bicycles
    assert infer_item_category("Гравийный велосипед Merida Silex 400") == "bicycles"
    assert infer_item_category("Horsk\u00e9 kolo Scott Scale 965") == "bicycles"

    # Furniture
    assert infer_item_category("Кожаный раскладной диван IKEA") == "furniture"
    assert infer_item_category("Офисный рабочий стол") == "furniture"

    # Books
    assert infer_item_category("Книга Гарри Поттер и философский камень") == "books"

    # Preserves explicit category
    assert infer_item_category("Нечто странное", current_category="furniture") == "furniture"

    # Fallback
    assert infer_item_category("Непонятный сувенир 123", current_category="general") == "general"


def test_get_marketplace_category_choice_bazos_and_canonical():
    # Bazos category tree mapping
    k, p = get_marketplace_category_choice("gpu", "bazos_cz")
    assert k == "pc/Grafické karty"
    assert "Grafické karty" in p

    k, p = get_marketplace_category_choice("laptops", "bazos_cz")
    assert k == "pc/Notebooky"
    assert "Notebooky" in p

    k, p = get_marketplace_category_choice("smartphones", "bazos_cz", text="Apple iPhone 14 Pro")
    assert k == "mobil/Apple"
    assert "Apple" in p

    # Sbazar with category tree
    k, p = get_marketplace_category_choice("gpu", "sbazar_cz")
    assert k == "pocitace/Grafické karty"
    assert "Grafické karty" in p

    # Sbazar category tree matching for sound cards
    k, p = get_marketplace_category_choice(
        "electronics",
        "sbazar_cz",
        text="Mobile Pre M-AUDIO (preamp / audio interface / zvuková karta)",
    )
    assert k == "hudebni-nastroje/Zvukové karty a audio rozhraní"
    assert "Zvukové karty a audio rozhraní" in p

    # Marketplace with category tree
    k, p = get_marketplace_category_choice("gpu", "bazar_cz")
    assert k == "pocitace/Grafické karty"
    assert "Grafické karty" in p

    # Non-tree marketplace
    k, p = get_marketplace_category_choice("gpu", "kleinanzeigen_de")
    assert k == "gpu"
    assert p == "Видеокарты"

    # Bazos category tree matching for sound cards
    k, p = get_marketplace_category_choice(
        "electronics",
        "bazos_cz",
        text="Mobile Pre M-AUDIO (preamp / audio interface / zvuková karta)",
    )
    assert k == "pc/Zvukové karty"
    assert "Zvukové karty" in p


def test_get_listing_category_options():
    bazos_opts = get_listing_category_options("bazos_cz")
    assert len(bazos_opts) > 0
    # Should have PC a IT
    pc_group = next((g for g in bazos_opts if "PC a IT" in g["group"]), None)
    assert pc_group is not None
    assert any(opt["key"] == "pc/Grafické karty" for opt in pc_group["options"])

    # Sbazar tree marketplace
    sbazar_opts = get_listing_category_options("sbazar_cz")
    assert len(sbazar_opts) == 13
    sbazar_pc = next((g for g in sbazar_opts if "Počítače a IT" in g["group"]), None)
    assert sbazar_pc is not None
    assert any(opt["key"] == "pocitace/Grafické karty" for opt in sbazar_pc["options"])

    # Bazar.cz tree marketplace
    bazar_opts = get_listing_category_options("bazar_cz")
    assert len(bazar_opts) == 16
    assert any("Počítače" in g["group"] for g in bazar_opts)

    # Non-tree marketplace
    klein_opts = get_listing_category_options("kleinanzeigen_de")
    assert len(klein_opts) == 1
    assert any(opt["key"] == "gpu" for opt in klein_opts[0]["options"])


def test_listing_detail_screen_renders_back_to_item_and_category_select():
    mock_session = MagicMock()
    mock_listing = SimpleNamespace(
        id="list-123",
        item_code="130",
        marketplace_key="bazos_cz",
        external_id=None,
        external_url=None,
        price=15000,
        currency="CZK",
        status="DRAFT",
        title="Radeon RX 7900 XTX",
        description="Отличная карта",
        category_key="pc/Grafické karty",
        category_path="PC a IT / Grafické karty",
        category_auto=True,
        lang="cs",
        photo_ids=[],
        first_published_at=None,
        expires_at=None,
    )
    mock_item = SimpleNamespace(code="130", title="Radeon RX 7900 XTX", category_key="gpu")

    def _get(model, ident):
        if ident == "list-123":
            return mock_listing
        if ident == "130":
            return mock_item
        return None

    mock_session.get.side_effect = _get
    mock_session.scalars.return_value.all.return_value = []

    client = TestClient(create_app())
    client.cookies.set("nextlife_token", "test_token_secret")

    with patch("nextlife.storage.db.get_db_session") as mock_db, patch(
        "nextlife.api.routes_listings.get_db_session"
    ) as mock_db2:
        mock_ctx = MagicMock()
        mock_ctx.__enter__.return_value = mock_session
        mock_ctx.__exit__.return_value = None
        mock_db.return_value = mock_ctx
        mock_db2.return_value = mock_ctx

        resp = client.get("/ui/listings/list-123?return_to=/ui/stock/130#listings")
        assert resp.status_code == 200
        html = resp.text

        # Verify Back to Item button
        assert 'data-testid="btn-back-to-item"' in html
        assert "Назад к предмету #130" in html
        assert "/ui/stock/130#listings" in html

        # Verify Category select and options
        assert 'data-testid="select-listing-category"' in html
        assert "pc/Grafické karty" in html
        assert "selected" in html

        # Verify Save and Back button
        assert 'data-testid="btn-save-and-back"' in html
        assert "Сохранить и вернуться к предмету" in html


def test_listing_detail_screen_without_return_to_and_inferred_category():
    """Verify opening listing directly from search without return_to doesn't crash on detached instance."""
    mock_session = MagicMock()
    mock_listing = SimpleNamespace(
        id="list-search-7900",
        item_code="130",
        marketplace_key="bazos_cz",
        external_id=None,
        external_url=None,
        price=21000,
        currency="CZK",
        status="DRAFT",
        title="AMD Radeon RX 7900 XTX 24GB",
        description="Флагманская карта",
        category_key="",
        category_path="",
        category_auto=False,
        lang="cs",
        photo_ids=[],
        first_published_at=None,
        expires_at=None,
    )
    mock_item = SimpleNamespace(code="130", title="AMD Radeon RX 7900 XTX", category_key="gpu")

    def _get(model, ident):
        if ident == "list-search-7900":
            return mock_listing
        if ident == "130":
            return mock_item
        return None

    mock_session.get.side_effect = _get
    mock_session.scalars.return_value.all.return_value = []

    client = TestClient(create_app())
    client.cookies.set("nextlife_token", "test_token_secret")

    with patch("nextlife.storage.db.get_db_session") as mock_db, patch(
        "nextlife.api.routes_listings.get_db_session"
    ) as mock_db2:
        mock_ctx = MagicMock()
        mock_ctx.__enter__.return_value = mock_session
        mock_ctx.__exit__.return_value = None
        mock_db.return_value = mock_ctx
        mock_db2.return_value = mock_ctx

        # Direct navigation from search without return_to parameter
        resp = client.get("/ui/listings/list-search-7900")
        assert resp.status_code == 200
        html = resp.text
        assert 'data-testid="btn-back-to-item"' in html
        assert "/ui/stock/130#listings" in html


def test_ui_save_listing_save_and_back_redirect():
    mock_session = MagicMock()
    mock_listing = SimpleNamespace(id="list-123", item_code="130")
    mock_session.get.return_value = mock_listing

    client = TestClient(create_app())
    client.cookies.set("nextlife_token", "test_token_secret")

    with patch("nextlife.storage.db.get_db_session") as mock_db, patch(
        "nextlife.api.routes_listings.get_db_session"
    ) as mock_db2, patch("nextlife.api.routes_listings.update_listing") as mock_upd:
        mock_ctx = MagicMock()
        mock_ctx.__enter__.return_value = mock_session
        mock_ctx.__exit__.return_value = None
        mock_db.return_value = mock_ctx
        mock_db2.return_value = mock_ctx
        mock_upd.return_value = mock_listing

        resp = client.post(
            "/ui/listings/list-123/save",
            data={
                "title": "New Title",
                "price": "14000",
                "category_key": "pc/Grafické karty",
                "return_to": "/ui/stock/130#listings",
                "submit_action": "save_and_back",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/ui/stock/130#listings"


def test_publish_approved_redirects_to_batch_and_renders_back_button():
    client = TestClient(create_app())
    client.cookies.set("nextlife_token", "test_token_secret")

    with patch("nextlife.storage.db.get_db_session") as mock_db, patch(
        "nextlife.api.routes_listings.get_db_session"
    ) as mock_db2, patch(
        "nextlife.api.routes_listings.publish_approved_listings", return_value="batch-abc-123"
    ):
        mock_session = MagicMock()
        mock_ctx = MagicMock()
        mock_ctx.__enter__.return_value = mock_session
        mock_ctx.__exit__.return_value = None
        mock_db.return_value = mock_ctx
        mock_db2.return_value = mock_ctx

        resp = client.post(
            "/ui/listings/publish-approved",
            data={"item_code": "130"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/ui/jobs/batches/batch-abc-123"

    with patch("nextlife.api.routes_jobs.get_batch_summary") as mock_sum:
        mock_sum.return_value = {
            "batch_id": "batch-abc-123",
            "item_code": "130",
            "total": 1,
            "succeeded": 1,
            "failed": 0,
            "running": 0,
            "pending": 0,
            "is_completed": True,
            "jobs": [{"id": "j1"}],
            "items": [{"state": "SUCCESS", "marketplace": "bazos_cz", "item_code": "130"}],
        }

        resp2 = client.get("/ui/jobs/batches/batch-abc-123")
        assert resp2.status_code == 200
        assert 'data-testid="btn-back-to-item-from-batch"' in resp2.text
        assert "/ui/stock/130#listings" in resp2.text


def test_listing_card_class_filter():
    from nextlife.api.routes import listing_card_class

    # 1. Draft (после создания) -> светло-желтый
    assert listing_card_class({"status": "DRAFT"}) == "listing-card-status-draft"
    assert listing_card_class({"status": "QUEUED"}) == "listing-card-status-draft"

    # 2. Approved (утверждено) -> светло-зелёный
    assert listing_card_class({"status": "APPROVED"}) == "listing-card-status-approved"

    # 3. Published / Updating (размещено) -> светло-голубой
    assert listing_card_class({"status": "PUBLISHED"}) == "listing-card-status-published"
    assert listing_card_class({"status": "UPDATING"}) == "listing-card-status-published"
    assert listing_card_class({"status": "ACTIVE"}) == "listing-card-status-published"
    assert listing_card_class({"status": "EXPIRED"}) == "listing-card-status-archived"
    assert listing_card_class(
        {"status": "ACTIVE", "expires_at": "2020-01-01T00:00:00+00:00"}
    ) == "listing-card-status-archived"
    assert listing_card_class(
        {"status": "PUBLISHED", "expires_at": "2030-01-15T12:00:00+00:00"}
    ) == "listing-card-status-published"

    # 4. Error / Failed -> светло-красный
    assert listing_card_class({"status": "FAILED"}) == "listing-card-status-error"
    assert listing_card_class({"status": "UNPUBLISH_FAILED"}) == "listing-card-status-error"
    assert listing_card_class({"status": "ERROR"}) == "listing-card-status-error"
    assert listing_card_class({"status": "DRAFT", "last_error_text": "Failed"}) == "listing-card-status-error"

    # 5. Archived -> нейтральный
    assert listing_card_class({"status": "ARCHIVED"}) == "listing-card-status-archived"


def test_real_batch_creation_and_view_report_not_404():
    """Verify that real get_batch_summary contains jobs/items and view_job_batch returns 200."""
    from decimal import Decimal
    from nextlife.jobs.manager import create_publish_batch, get_batch_summary
    from nextlife.storage.db import get_db_session
    from nextlife.storage.models import Item, Job, Listing

    with get_db_session() as session:
        session.query(Listing).filter(Listing.item_code == "777").delete()
        session.query(Item).filter(Item.code == "777").delete()
        # Stale PUBLISH_LISTING jobs from earlier runs must not trip the
        # duplicate guard inside create_publish_batch.
        session.query(Job).filter(Job.payload["item_code"].astext == "777").delete()
        session.flush()

        # Create item and listing in DB
        it = Item(code="777", title="Batch Test Item", kind="SELL", category_key="gpu", condition_key="used", status="READY_FOR_SALE")
        session.add(it)
        session.flush()

        listing = Listing(
            item_code="777",
            marketplace_key="bazos_cz",
            price=Decimal("1000"),
            currency="CZK",
            price_base=Decimal("1000"),
            status="APPROVED",
            title="Batch Listing",
        )
        session.add(listing)
        session.flush()

        batch_id = create_publish_batch(session, [listing.id])
        session.commit()

        summary = get_batch_summary(session, batch_id)
        assert summary["total"] == 1
        assert "items" in summary and len(summary["items"]) == 1
        assert "jobs" in summary and len(summary["jobs"]) == 1

    client = TestClient(create_app())
    client.cookies.set("nextlife_token", "test_token_secret")

    resp = client.get(f"/ui/jobs/batches/{batch_id}")
    assert resp.status_code == 200
    assert "Отчёт размещения" in resp.text
    assert "bazos_cz" in resp.text


