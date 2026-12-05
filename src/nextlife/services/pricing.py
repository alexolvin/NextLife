"""Marketplace pricing and commission calculation services.

TZ rule:
For Aukro.cz (and platforms with seller commission fees), the commission fee
must be added to the lot target price so that after fee deduction, the seller receives
the full original amount.
Formula:
    price_mp = round(price_lot / (1.0 - commission_rate))
Example:
    For electronics on Aukro (6% commission), a lot with target price 899 Kč
    has an Aukro listing price of:
    round(899 / (1.0 - 0.06)) = round(956.38) = 956 Kč.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from nextlife.core.config import load_config

DEFAULT_COMMISSION_RATES: dict[str, float] = {
    "aukro_cz": 0.06,  # 6% commission on Aukro for electronics / standard sales
}


def get_marketplace_commission_rate(marketplace_key: str, category_key: str = "") -> float:
    """Return the platform commission rate (as a float between 0.0 and 1.0)."""
    cfg = load_config()
    mp_cfg = cfg.marketplaces.get(marketplace_key) if hasattr(cfg, "marketplaces") else None
    if mp_cfg and hasattr(mp_cfg, "commission"):
        comm = getattr(mp_cfg, "commission")
        if isinstance(comm, dict):
            cats = comm.get("categories") or {}
            if category_key and category_key in cats:
                return float(cats[category_key])
            if "default_rate" in comm:
                return float(comm["default_rate"])
    return DEFAULT_COMMISSION_RATES.get(marketplace_key, 0.0)


def calculate_marketplace_price(
    price: Decimal | float | int | str,
    marketplace_key: str,
    category_key: str = "",
) -> Decimal:
    """Calculate the marketplace selling price accounting for platform commission.

    Formula: price_mp = round(price_lot / (1.0 - commission_rate))
    """
    if not price:
        return Decimal("0")
    base_val = Decimal(str(price))
    rate = get_marketplace_commission_rate(marketplace_key, category_key)
    if rate > 0.0 and rate < 1.0:
        divisor = Decimal("1.0") - Decimal(str(rate))
        adjusted = round(base_val / divisor)
        return Decimal(str(int(adjusted)))
    return base_val
