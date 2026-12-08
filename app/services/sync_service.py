from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.shop import ShopInstallation
from app.models.sync_log import SyncLog
from app.services.sap_service import fetch_price_for_sku
from app.services.shopify_service import list_variants, update_variant_price


async def sync_one_sku(db: Session, shop: ShopInstallation, sku: str) -> dict:
    log = SyncLog(shop_domain=shop.shop_domain, sku=sku, status="Failed")
    db.add(log)
    try:
        if not settings.sap_price_confirmed:
            raise RuntimeError("Price sync is disabled until SAP Rate, currency, tax and KPEIN pricing-unit meaning are confirmed. Set SAP_PRICE_CONFIRMED=true only after confirmation.")
        sap_price = await fetch_price_for_sku(sku)
        log.sap_price = sap_price
        variants = [v for v in await list_variants(shop) if v["sku"] == sku]
        if not variants:
            log.status = "Failed"
            log.error_message = "No Shopify variant has this exact SKU."
            db.commit()
            raise LookupError(log.error_message)
        if len(variants) > 1:
            log.error_message = "More than one Shopify variant has this SKU; update was not attempted."
            db.commit()
            raise ValueError(log.error_message)
        variant = variants[0]
        old_price = Decimal(str(variant["price"]))
        log.shopify_old_price = old_price
        if old_price == sap_price:
            log.status = "Skipped"
            log.shopify_new_price = old_price
            db.commit()
            return {"status": "Skipped", "sku": sku, "old_price": str(old_price), "new_price": str(old_price), "message": "Price already matches."}
        updated = await update_variant_price(shop, variant["product_id"], variant["variant_id"], format(sap_price, "f"))
        log.status = "Updated"
        log.shopify_new_price = Decimal(str(updated["price"]))
        db.commit()
        return {"status": "Updated", "sku": sku, "old_price": str(old_price), "new_price": str(log.shopify_new_price)}
    except Exception as exc:
        if log.error_message is None:
            log.error_message = str(exc)[:2000]
        if log.status != "Skipped":
            log.status = "Failed"
        db.commit()
        raise
