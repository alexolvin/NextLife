.PHONY: install uninstall test gates mypy ruff secrets verify purge-history deploy-history-retention deploy-listing-recheck deploy-listing-prepare deploy-listing-publish deploy-marketplace-env

VENV := .venv

secrets:
	$(VENV)/bin/python scripts/secrets.py

install:
	@if [ "$$(id -u)" = "0" ]; then scripts/install.sh; else sudo scripts/install.sh; fi

uninstall:
	@if [ "$$(id -u)" = "0" ]; then scripts/uninstall.sh; else sudo scripts/uninstall.sh; fi

test:
	$(VENV)/bin/python -m pytest tests/ --ignore=tests/e2e -q

# V1.1: full verification — unit tests + E2E Playwright (isolated server on test DB).
# NEXTLIFE_WEB_TOKEN is auto-set by conftest; no production credentials needed.
verify:
	$(VENV)/bin/python -m pytest tests/ --ignore=tests/e2e -q
	$(VENV)/bin/python -m pytest tests/e2e/ -v

gates:
	$(VENV)/bin/python scripts/check_secrets.py
	$(VENV)/bin/python scripts/check_hardcode.py

mypy:
	$(VENV)/bin/python -m mypy src

ruff:
	$(VENV)/bin/ruff check src scripts

# Delete photos, search logs and publish evidence older than history_retention_days.
purge-history:
	$(VENV)/bin/python -m nextlife.services.history_retention

# Copy the retention job into the running tree and restart the worker. Needs root
# because /opt/nextlife/app is not group-writable for new files.
deploy-history-retention:
	install -o nextlife -g nextlife -m 660 src/nextlife/services/history_retention.py /opt/nextlife/app/src/nextlife/services/history_retention.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/history_files.py /opt/nextlife/app/src/nextlife/services/history_files.py
	install -o nextlife -g nextlife -m 660 src/nextlife/jobs/worker.py /opt/nextlife/app/src/nextlife/jobs/worker.py
	install -o nextlife -g nextlife -m 660 src/nextlife/core/config.py /opt/nextlife/app/src/nextlife/core/config.py
	install -o nextlife -g nextlife -m 660 src/nextlife/core/secrets.py /opt/nextlife/app/src/nextlife/core/secrets.py
	install -o nextlife -g nextlife -m 660 config/nextlife.yaml /opt/nextlife/app/config/nextlife.yaml
	systemctl restart nextlife-worker

# Copy the listing-recheck repair into the running tree and restart the web UI.
deploy-listing-recheck:
	install -o nextlife -g nextlife -m 660 src/nextlife/services/listings_reconcile.py /opt/nextlife/app/src/nextlife/services/listings_reconcile.py
	install -o nextlife -g nextlife -m 660 src/nextlife/api/ui_labels.py /opt/nextlife/app/src/nextlife/api/ui_labels.py
	install -o nextlife -g nextlife -m 660 src/nextlife/api/routes.py /opt/nextlife/app/src/nextlife/api/routes.py
	install -o nextlife -g nextlife -m 660 src/nextlife/api/routes_listings.py /opt/nextlife/app/src/nextlife/api/routes_listings.py
	install -o nextlife -g nextlife -m 660 templates/web/stock_item.html /opt/nextlife/app/templates/web/stock_item.html
	install -o nextlife -g nextlife -m 660 templates/web/listings.html /opt/nextlife/app/templates/web/listings.html
	install -o nextlife -g nextlife -m 660 templates/web/listing_detail.html /opt/nextlife/app/templates/web/listing_detail.html
	systemctl restart nextlife-web

# Copy the prepare-price fix and the listing action bar into the running tree.
deploy-listing-prepare:
	install -o nextlife -g nextlife -m 660 src/nextlife/services/listings.py /opt/nextlife/app/src/nextlife/services/listings.py
	install -o nextlife -g nextlife -m 660 src/nextlife/api/routes_listings.py /opt/nextlife/app/src/nextlife/api/routes_listings.py
	install -o nextlife -g nextlife -m 660 src/nextlife/api/static/app.css /opt/nextlife/app/src/nextlife/api/static/app.css
	install -o nextlife -g nextlife -m 660 templates/web/stock_item.html /opt/nextlife/app/templates/web/stock_item.html
	systemctl restart nextlife-web

# Expired-ad approval and the publish attempt path.
deploy-listing-publish:
	install -o nextlife -g nextlife -m 660 src/nextlife/services/listings.py /opt/nextlife/app/src/nextlife/services/listings.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/listings_ops.py /opt/nextlife/app/src/nextlife/services/listings_ops.py
	install -o nextlife -g nextlife -m 660 src/nextlife/jobs/worker_handlers.py /opt/nextlife/app/src/nextlife/jobs/worker_handlers.py
	install -o nextlife -g nextlife -m 660 src/nextlife/jobs/worker.py /opt/nextlife/app/src/nextlife/jobs/worker.py
	install -o nextlife -g nextlife -m 660 src/nextlife/jobs/manager.py /opt/nextlife/app/src/nextlife/jobs/manager.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/aukro_android_publish.py /opt/nextlife/app/src/nextlife/services/aukro_android_publish.py
	# Phase 2: ON_MODERATION status, closed-loop verification and re-poll chain.
	install -o nextlife -g nextlife -m 660 src/nextlife/core/status.py /opt/nextlife/app/src/nextlife/core/status.py
	install -o nextlife -g nextlife -m 660 src/nextlife/api/ui_labels.py /opt/nextlife/app/src/nextlife/api/ui_labels.py
	install -o nextlife -g nextlife -m 660 src/nextlife/api/routes_listings.py /opt/nextlife/app/src/nextlife/api/routes_listings.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/listings_reconcile.py /opt/nextlife/app/src/nextlife/services/listings_reconcile.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/listings_sort.py /opt/nextlife/app/src/nextlife/services/listings_sort.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/connectors_map.py /opt/nextlife/app/src/nextlife/services/connectors_map.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/stock.py /opt/nextlife/app/src/nextlife/services/stock.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/sbazar_android_publish.py /opt/nextlife/app/src/nextlife/services/sbazar_android_publish.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/sbazar_form.py /opt/nextlife/app/src/nextlife/services/sbazar_form.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/sbazar_ui.py /opt/nextlife/app/src/nextlife/services/sbazar_ui.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/bazos_android_publish.py /opt/nextlife/app/src/nextlife/services/bazos_android_publish.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/facebook_android_publish.py /opt/nextlife/app/src/nextlife/services/facebook_android_publish.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/vinted_android_publish.py /opt/nextlife/app/src/nextlife/services/vinted_android_publish.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/category_gate.py /opt/nextlife/app/src/nextlife/services/category_gate.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/marketplace_credentials.py /opt/nextlife/app/src/nextlife/services/marketplace_credentials.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/annonce_browser.py /opt/nextlife/app/src/nextlife/services/annonce_browser.py
	install -o nextlife -g nextlife -m 660 src/nextlife/services/direct_browser_publish.py /opt/nextlife/app/src/nextlife/services/direct_browser_publish.py
	install -o nextlife -g nextlife -m 660 src/nextlife/connectors/annonce.py /opt/nextlife/app/src/nextlife/connectors/annonce.py
	install -o nextlife -g nextlife -m 660 src/nextlife/connectors/bazar.py /opt/nextlife/app/src/nextlife/connectors/bazar.py
	install -o nextlife -g nextlife -m 660 src/nextlife/connectors/hyperinzerce.py /opt/nextlife/app/src/nextlife/connectors/hyperinzerce.py
	install -o nextlife -g nextlife -m 660 src/nextlife/connectors/ebay.py /opt/nextlife/app/src/nextlife/connectors/ebay.py
	install -o nextlife -g nextlife -m 660 src/nextlife/connectors/facebook.py /opt/nextlife/app/src/nextlife/connectors/facebook.py
	install -o nextlife -g nextlife -m 660 src/nextlife/connectors/vinted.py /opt/nextlife/app/src/nextlife/connectors/vinted.py
	install -o nextlife -g nextlife -m 660 templates/web/listing_detail.html /opt/nextlife/app/templates/web/listing_detail.html
	install -o nextlife -g nextlife -m 660 templates/web/job_batch.html /opt/nextlife/app/templates/web/job_batch.html
	install -o nextlife -g nextlife -m 660 templates/web/stock_item.html /opt/nextlife/app/templates/web/stock_item.html
	install -o nextlife -g nextlife -m 660 templates/web/listings.html /opt/nextlife/app/templates/web/listings.html
	install -o nextlife -g nextlife -m 660 templates/web/base.html /opt/nextlife/app/templates/web/base.html
	# Phase 1.7: интерфейс фото + разрешение до публикации.
	install -o nextlife -g nextlife -m 660 src/nextlife/media/profiles.py /opt/nextlife/app/src/nextlife/media/profiles.py
	install -o nextlife -g nextlife -m 660 src/nextlife/api/routes.py /opt/nextlife/app/src/nextlife/api/routes.py
	install -o nextlife -g nextlife -m 660 src/nextlife/api/routes_stock.py /opt/nextlife/app/src/nextlife/api/routes_stock.py
	install -o nextlife -g nextlife -m 660 templates/web/_photo_gallery.html /opt/nextlife/app/templates/web/_photo_gallery.html
	install -o nextlife -g nextlife -m 660 src/nextlife/api/static/app.css /opt/nextlife/app/src/nextlife/api/static/app.css
	systemctl restart nextlife-web
	systemctl restart nextlife-worker

# Copy the eight browser-login keys into the service env. Names only, no values.
deploy-marketplace-env:
	python3 scripts/merge_marketplace_env.py
	install -o nextlife -g nextlife -m 640 /tmp/nl-app.env /opt/nextlife/app/.env
	rm -f /tmp/nl-app.env
