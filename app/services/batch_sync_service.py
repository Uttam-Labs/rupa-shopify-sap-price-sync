from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import time
from uuid import uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.auto_sync_state import AutoSyncState
from app.models.catalog_item import SapCatalogItem
from app.models.shop import ShopInstallation
from app.services.shopify_service import get_shop_pricing_settings, list_variants
from app.services.sync_service import sync_one_sku


def _rounded(value: object) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _release(state: AutoSyncState) -> None:
    state.lease_token = None
    state.lease_expires_at = None
    state.last_call_at = datetime.now(timezone.utc)


async def run_price_sync_batch(
    db: Session,
    shop: ShopInstallation,
    *,
    batch_size: int = 1000,
    max_seconds: int = 240,
) -> dict:
    """Resume a per-store mismatch sweep and persist its cursor after every SKU."""
    if not settings.sap_price_confirmed:
        return {"shop": shop.shop_domain, "status": "paused", "message": "Automatic price sync is paused by SAP_PRICE_CONFIRMED."}

    state = db.get(AutoSyncState, shop.shop_domain)
    if state is None:
        state = AutoSyncState(shop_domain=shop.shop_domain)
        db.add(state)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
        state = db.get(AutoSyncState, shop.shop_domain)

    now = datetime.now(timezone.utc)
    token = str(uuid4())
    claim = db.execute(
        update(AutoSyncState)
        .where(
            AutoSyncState.shop_domain == shop.shop_domain,
            or_(AutoSyncState.lease_expires_at.is_(None), AutoSyncState.lease_expires_at < now),
        )
        .values(lease_token=token, lease_expires_at=now + timedelta(minutes=10))
    )
    db.commit()
    state = db.get(AutoSyncState, shop.shop_domain)
    if claim.rowcount != 1:
        return {
            "shop": shop.shop_domain,
            "status": "already_running",
            "cursor": state.cursor_sku,
            "total_mismatches": state.total_mismatches,
            "updated_this_run": state.updated_count,
            "failed_attempts_this_run": state.failed_count,
            "remaining_to_sync": max(0, state.total_mismatches - state.updated_count),
            "message": "A price sync call is already processing this store.",
        }

    started_call = time.monotonic()
    new_run = state.status in {"not_started", "complete"}
    if new_run:
        state.status = "in_progress"
        state.cursor_sku = None
        state.total_mismatches = 0
        state.processed_count = 0
        state.updated_count = 0
        state.failed_count = 0
        state.pass_number = 1
        state.started_at = now
        state.completed_at = None
        state.last_error = None
        db.commit()

    try:
        variants = await list_variants(shop, db=db, include_images=False)
        shop_pricing = await get_shop_pricing_settings(shop, db=db)
        variants_by_sku: dict[str, list[dict]] = {}
        for variant in variants:
            sku = str(variant.get("sku") or "").strip()
            if sku:
                variants_by_sku.setdefault(sku, []).append(variant)

        catalog = db.scalars(select(SapCatalogItem).order_by(SapCatalogItem.sku)).all()
        missing_count = 0
        duplicate_count = 0
        mismatches: list[tuple[SapCatalogItem, dict]] = []
        for item in catalog:
            matches = variants_by_sku.get(item.sku, [])
            if not matches:
                missing_count += 1
            elif len(matches) > 1:
                duplicate_count += 1
            elif _rounded(item.sap_price) != _rounded(matches[0]["price"]):
                mismatches.append((item, matches[0]))

        if new_run:
            state.total_mismatches = len(mismatches)
            db.commit()

        remaining_after_cursor = [
            pair for pair in mismatches
            if state.cursor_sku is None or pair[0].sku > state.cursor_sku
        ]
        if not remaining_after_cursor and state.cursor_sku is not None:
            if mismatches:
                # A previous pass reached the end with failed items still mismatched.
                # Start another pass on the next cron call so those items are retried.
                state.cursor_sku = None
                state.pass_number += 1
                state.last_error = state.last_error or "Some mismatches remain; another pass will retry them."
                _release(state)
                db.commit()
                return {
                    "shop": shop.shop_domain,
                    "status": "in_progress",
                    "pass": state.pass_number,
                    "processed_this_call": 0,
                    "updated_this_call": 0,
                    "failed_this_call": 0,
                    "total_mismatches": state.total_mismatches,
                    "remaining_to_sync": len(mismatches),
                    "not_found": missing_count,
                    "duplicate_sku": duplicate_count,
                    "cursor": None,
                    "message": "This pass reached the end. Remaining failed items will be retried on the next call.",
                }
            state.status = "complete"
            state.cursor_sku = None
            state.completed_at = datetime.now(timezone.utc)
            state.last_error = None
            _release(state)
            db.commit()
            return {
                "shop": shop.shop_domain,
                "status": "complete",
                "pass": state.pass_number,
                "processed_this_call": 0,
                "updated_this_call": 0,
                "failed_this_call": 0,
                "total_mismatches": state.total_mismatches,
                "remaining_to_sync": 0,
                "not_found": missing_count,
                "duplicate_sku": duplicate_count,
                "cursor": None,
                "message": "All uniquely matched SAP and Shopify prices are in sync.",
            }

        if not mismatches:
            state.status = "complete"
            state.cursor_sku = None
            state.completed_at = datetime.now(timezone.utc)
            _release(state)
            db.commit()
            return {
                "shop": shop.shop_domain,
                "status": "complete",
                "pass": state.pass_number,
                "processed_this_call": 0,
                "updated_this_call": 0,
                "failed_this_call": 0,
                "total_mismatches": state.total_mismatches,
                "remaining_to_sync": 0,
                "not_found": missing_count,
                "duplicate_sku": duplicate_count,
                "cursor": None,
                "message": "All uniquely matched SAP and Shopify prices are in sync.",
            }

        # On a resumed run, recompute the remaining total from Shopify's live prices.
        remaining_before = len(mismatches)
        if not new_run:
            state.total_mismatches = max(state.total_mismatches, state.updated_count + remaining_before)
        start_sku = remaining_after_cursor[0][0].sku
        processed = updated = failed = 0
        last_processed_sku = None
        failures: list[dict] = []
        hit_deadline = False

        for item, variant in remaining_after_cursor:
            if processed >= batch_size or time.monotonic() - started_call >= max_seconds:
                hit_deadline = True
                break
            item_status = "Failed"
            try:
                result = await sync_one_sku(
                    db,
                    shop,
                    item.sku,
                    sap_price=item.sap_price,
                    variants=variants,
                    shop_pricing=shop_pricing,
                )
                item_status = result.get("status", "Failed")
                if item_status == "Updated":
                    variant["price"] = result["new_price"]
                    updated += 1
                elif item_status == "Failed":
                    failed += 1
                    failures.append({"sku": item.sku, "message": result.get("message", "Sync failed.")})
            except Exception as exc:
                failed += 1
                failures.append({"sku": item.sku, "message": str(exc)[:500]})

            state.cursor_sku = item.sku
            last_processed_sku = item.sku
            state.processed_count += 1
            state.updated_count += 1 if item_status == "Updated" else 0
            state.failed_count += 1 if item_status == "Failed" else 0
            processed += 1
            db.commit()

        remaining = sum(
            1 for item, variant in mismatches
            if _rounded(item.sap_price) != _rounded(variant["price"])
        )
        has_more_after_cursor = any(item.sku > (state.cursor_sku or "") for item, _ in mismatches)
        if remaining == 0:
            state.status = "complete"
            state.cursor_sku = None
            state.completed_at = datetime.now(timezone.utc)
            state.last_error = None
        else:
            state.status = "in_progress"
            state.completed_at = None
            state.last_error = "; ".join(f"{item['sku']}: {item['message']}" for item in failures)[:4000] or None
            if not has_more_after_cursor and not hit_deadline:
                # Retry any transient failures from the beginning on the next call.
                state.cursor_sku = None
                state.pass_number += 1

        _release(state)
        db.commit()
        duration = round(time.monotonic() - started_call, 2)
        summary = {
            "shop": shop.shop_domain,
            "status": state.status,
            "pass": state.pass_number,
            "processed_this_call": processed,
            "updated_this_call": updated,
            "failed_this_call": failed,
            "total_mismatches": state.total_mismatches,
            "updated_this_run": state.updated_count,
            "failed_attempts_this_run": state.failed_count,
            "remaining_to_sync": remaining,
            "not_found": missing_count,
            "duplicate_sku": duplicate_count,
            "from_sku": start_sku if processed else None,
            "through_sku": last_processed_sku or state.cursor_sku,
            "cursor": state.cursor_sku,
            "duration_seconds": duration,
            "errors": failures[:25],
            "message": (
                f"Sync call finished: {updated} updated, {failed} failed, "
                f"{remaining} price mismatches remain."
            ),
        }
        return summary
    except Exception as exc:
        state.status = "in_progress"
        state.last_error = str(exc)[:4000]
        _release(state)
        db.commit()
        return {
            "shop": shop.shop_domain,
            "status": "in_progress",
            "processed_this_call": 0,
            "updated_this_call": 0,
            "failed_this_call": 0,
            "cursor": state.cursor_sku,
            "error": str(exc)[:1000],
            "message": "Could not finish this call. Progress is saved and the next cron call can resume.",
        }
