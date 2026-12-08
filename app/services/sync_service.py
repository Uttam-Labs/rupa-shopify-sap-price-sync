from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.shop import ShopInstallation
from app.models.shop_price_setting import ShopPriceSetting
from app.models.sync_log import SyncLog
from app.services.sap_service import fetch_price_for_sku
from app.services.shopify_service import get_shop_pricing_settings, list_variants, update_variant_price


async def sync_one_sku(
    db: Session,
    shop: ShopInstallation,
    sku: str,
    sap_price: Decimal | None = None,
    variants: list[dict] | None = None,
    shop_pricing: dict | None = None,
) -> dict:
    log = SyncLog(shop_domain=shop.shop_domain, sku=sku, status="Failed")
    db.add(log)
    try:
        matching_variants = [v for v in (variants if variants is not None else await list_variants(shop, db=db)) if v["sku"] == sku]
        if not matching_variants:
            log.status = "Not found"
            log.error_message = "No Shopify variant has this exact SKU."
            log.sap_price = sap_price
            db.commit()
            return {"status": "Not found", "sku": sku, "sap_price": str(sap_price) if sap_price is not None else None, "message": log.error_message}
        if len(matching_variants) > 1:
            log.error_message = "More than one Shopify variant has this SKU; update was not attempted."
            db.commit()
            raise ValueError(log.error_message)
        if not settings.sap_price_confirmed:
            raise RuntimeError("Price sync is paused. Confirmed SAP pricing is INR, tax-inclusive, per piece; set SAP_PRICE_CONFIRMED=true to enable it.")
        if shop_pricing is not None and shop_pricing.get("_error"):
            raise RuntimeError(f"Could not verify Shopify currency and tax settings: {shop_pricing['_error']}")
        pricing = shop_pricing if shop_pricing is not None else await get_shop_pricing_settings(shop, db=db)
        currency = str(pricing.get("currencyCode") or "").upper()
        if currency != "INR":
            if currency != "USD":
                raise RuntimeError(f"SAP Rate is in INR, but this Shopify store uses unsupported base currency {currency or 'unknown'}. Sync was not attempted.")
        if pricing.get("taxesIncluded") is not True:
            raise RuntimeError("SAP Rate includes tax, but this Shopify store is not configured for tax-inclusive product prices. Enable tax-inclusive pricing in Shopify settings before syncing.")
        if sap_price is None:
            sap_price = await fetch_price_for_sku(sku)
        log.sap_price = sap_price
        variant = matching_variants[0]
        rate = Decimal("1")
        if currency == "USD":
            price_setting = db.get(ShopPriceSetting, shop.shop_domain)
            if price_setting is None:
                raise RuntimeError("Set the INR-to-USD conversion rate for this store on the Settings page before syncing.")
            rate = Decimal(str(price_setting.inr_to_shop_rate))
        shop_price = (sap_price * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        old_price = Decimal(str(variant["price"]))
        log.shopify_old_price = old_price
        if old_price == shop_price:
            log.status = "Skipped"
            log.shopify_new_price = old_price
            db.commit()
            return {"status": "Skipped", "sku": sku, "sap_price": str(sap_price), "old_price": str(old_price), "new_price": str(old_price), "message": "Price already matches."}
        updated = await update_variant_price(shop, variant["product_id"], variant["variant_id"], format(shop_price, "f"), db=db)
        log.status = "Updated"
        log.shopify_new_price = Decimal(str(updated["price"]))
        db.commit()
        return {"status": "Updated", "sku": sku, "sap_price": str(sap_price), "old_price": str(old_price), "new_price": str(log.shopify_new_price), "shop_currency": currency, "conversion_rate": str(rate)}
    except Exception as exc:
        if log.error_message is None:
            log.error_message = str(exc)[:2000]
        if log.status != "Skipped":
            log.status = "Failed"
        db.commit()
        raise
