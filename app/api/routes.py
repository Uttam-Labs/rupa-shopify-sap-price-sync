import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, exists, func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database.connection import get_db
from app.models.session import LoginSession
from app.models.shop import OAuthState, ShopInstallation
from app.models.sync_log import SyncLog
from app.models.catalog_item import SapCatalogItem
from app.models.shopify_sku_cache import ShopifySkuCache
from app.models.admin_setting import AdminSetting
from app.services.auth_service import SESSION_COOKIE, authenticate_user, create_session, get_current_user, hash_session_token, set_session_cookie
from app.services.shopify_service import authorization_url, exchange_code, normalize_shop_domain
from app.services.sync_service import sync_one_sku
from app.services.batch_sync_service import run_price_sync_batch
from app.services.sap_service import fetch_sap_catalog
from app.services.shopify_service import get_shop_pricing_settings, list_variants
from app.services.token_crypto import encrypt_token

router = APIRouter()
logger = logging.getLogger(__name__)
STATIC = Path(__file__).resolve().parents[1] / "static"


class LoginInput(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=1024)


class SyncInput(BaseModel):
    shop: str = Field(min_length=1, max_length=255)
    sku: str = Field(min_length=1, max_length=255)


class BulkSyncInput(BaseModel):
    shop: str = Field(min_length=1, max_length=255)
    skus: list[str] = Field(min_length=1, max_length=250)


class AdminSettingsInput(BaseModel):
    log_retention_days: int = Field(ge=1, le=365)




def require_user(request: Request, db: Session) -> tuple:
    authenticated = get_current_user(request, db)
    if authenticated is None:
        raise HTTPException(status_code=401, detail="Please log in.")
    return authenticated


def require_csrf(request: Request, db: Session) -> tuple:
    authenticated = require_user(request, db)
    supplied = request.headers.get("x-csrf-token", "")
    if not supplied or not hmac.compare_digest(supplied, authenticated[1].csrf_token):
        raise HTTPException(status_code=403, detail="Invalid request token. Refresh the page and try again.")
    return authenticated


def shopify_callback_hmac(params) -> str:
    """Compute Shopify OAuth callback HMAC from every query field except hmac."""
    # Match Shopify's authorization-code example: one value per query key,
    # sorted by key, with values URL-decoded by the framework.
    values = dict(params.items())
    values.pop("hmac", None)
    canonical = "&".join(
        f"{key}={value}"
        for key, value in sorted(values.items())
    )
    return hmac.new(
        settings.shopify_api_secret.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


@router.get("/", include_in_schema=False)
def home(request: Request, db: Session = Depends(get_db)):
    return FileResponse(STATIC / ("dashboard.html" if get_current_user(request, db) else "login.html"))


@router.get("/dashboard", include_in_schema=False)
def dashboard_page(request: Request, db: Session = Depends(get_db)):
    if get_current_user(request, db) is None:
        return RedirectResponse("/login", status_code=303)
    return FileResponse(STATIC / "dashboard.html")


@router.get("/catalog", include_in_schema=False)
def catalog_page(request: Request, db: Session = Depends(get_db)):
    if get_current_user(request, db) is None:
        return RedirectResponse("/login", status_code=303)
    return FileResponse(STATIC / "catalog.html")


@router.get("/logs", include_in_schema=False)
def logs_page(request: Request, db: Session = Depends(get_db)):
    if get_current_user(request, db) is None:
        return RedirectResponse("/login", status_code=303)
    return FileResponse(STATIC / "logs.html")


@router.get("/settings", include_in_schema=False)
def settings_page(request: Request, db: Session = Depends(get_db)):
    if get_current_user(request, db) is None:
        return RedirectResponse("/login", status_code=303)
    return FileResponse(STATIC / "settings.html")


@router.get("/api/admin/settings")
def get_admin_settings(request: Request, db: Session = Depends(get_db)):
    require_user(request, db)
    setting = db.get(AdminSetting, "log_retention_days")
    return {"log_retention_days": int(setting.value) if setting else 2}


@router.put("/api/admin/settings")
def update_admin_settings(payload: AdminSettingsInput, request: Request, db: Session = Depends(get_db)):
    require_csrf(request, db)
    setting = db.get(AdminSetting, "log_retention_days")
    if setting is None:
        setting = AdminSetting(key="log_retention_days", value=str(payload.log_retention_days))
        db.add(setting)
    else:
        setting.value = str(payload.log_retention_days)
    db.commit()
    return {"log_retention_days": payload.log_retention_days, "message": "Admin settings saved."}


@router.get("/login", include_in_schema=False)
def login_page():
    return FileResponse(STATIC / "login.html")


@router.post("/api/auth/login")
def login(payload: LoginInput, request: Request, response: Response, db: Session = Depends(get_db)):
    origin = request.headers.get("origin")
    expected = str(request.base_url).rstrip("/")
    if origin and origin.rstrip("/") != expected:
        raise HTTPException(status_code=403, detail="Login request origin was rejected.")
    user = authenticate_user(db, payload.email, payload.password)
    if user is None:
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    token, _csrf = create_session(db, user)
    set_session_cookie(response, token)
    return {"ok": True}


@router.post("/api/auth/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    _user, session = require_csrf(request, db)
    db.delete(session)
    db.commit()
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/api/auth/me")
def who_am_i(request: Request, db: Session = Depends(get_db)):
    user, session = require_user(request, db)
    return {"email": user.email, "csrf_token": session.csrf_token}


@router.get("/shopify/install", include_in_schema=False)
def install_shopify(shop: str, db: Session = Depends(get_db)):
    if not settings.shopify_api_key or not settings.shopify_api_secret:
        raise HTTPException(status_code=503, detail="Set SHOPIFY_API_KEY and SHOPIFY_API_SECRET first.")
    if len(settings.app_secret_key) < 32:
        raise HTTPException(status_code=503, detail="Set APP_SECRET_KEY to a random value of at least 32 characters before installing Shopify.")
    if settings.app_url.startswith("http://") and "127.0.0.1" not in settings.app_url and "localhost" not in settings.app_url:
        raise HTTPException(status_code=500, detail="Shopify app URL must use HTTPS.")
    try:
        shop_domain = normalize_shop_domain(shop)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    state = secrets.token_urlsafe(32)
    db.add(OAuthState(
        state_hash=hashlib.sha256(state.encode("utf-8")).hexdigest(),
        shop_domain=shop_domain,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    ))
    db.commit()
    return RedirectResponse(authorization_url(shop_domain, state), status_code=302)


@router.get("/shopify/callback", include_in_schema=False)
async def shopify_callback(request: Request, db: Session = Depends(get_db)):
    supplied_hmac = request.query_params.get("hmac", "")
    expected_hmac = shopify_callback_hmac(request.query_params)
    if not supplied_hmac or not hmac.compare_digest(supplied_hmac, expected_hmac):
        logger.warning(
            "Shopify OAuth callback HMAC rejected; secret_configured=%s, query_keys=%s",
            bool(settings.shopify_api_secret),
            ",".join(sorted(request.query_params.keys())),
        )
        raise HTTPException(status_code=401, detail="Shopify callback signature is invalid.")
    try:
        shop_domain = normalize_shop_domain(request.query_params.get("shop", ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    state = request.query_params.get("state", "")
    state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
    oauth_state = db.scalar(select(OAuthState).where(OAuthState.state_hash == state_hash))
    if oauth_state is None or oauth_state.shop_domain != shop_domain:
        raise HTTPException(status_code=400, detail="Shopify authorization state is invalid or expired.")
    expires = oauth_state.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    db.delete(oauth_state)
    if expires <= datetime.now(timezone.utc):
        db.commit()
        raise HTTPException(status_code=400, detail="Shopify authorization state has expired. Start installation again.")
    code = request.query_params.get("code")
    if not code:
        db.commit()
        raise HTTPException(status_code=400, detail="Shopify did not return an authorization code.")
    token_payload = await exchange_code(shop_domain, code)
    access_token = token_payload.get("access_token")
    refresh_token = token_payload.get("refresh_token")
    expires_in = token_payload.get("expires_in")
    refresh_token_expires_in = token_payload.get("refresh_token_expires_in")
    if not access_token or not refresh_token or not expires_in or not refresh_token_expires_in:
        db.commit()
        raise HTTPException(status_code=502, detail="Shopify did not return an expiring access-token and refresh-token pair. Check the Shopify app's token configuration and reinstall.")
    try:
        access_lifetime = int(expires_in)
        refresh_lifetime = int(refresh_token_expires_in)
    except (TypeError, ValueError) as exc:
        db.commit()
        raise HTTPException(status_code=502, detail="Shopify returned invalid token expiry values. Reinstall the app and try again.") from exc
    if access_lifetime <= 0 or refresh_lifetime <= 0:
        db.commit()
        raise HTTPException(status_code=502, detail="Shopify returned invalid token expiry values. Reinstall the app and try again.")
    installed_at = datetime.now(timezone.utc)
    installation = db.scalar(select(ShopInstallation).where(ShopInstallation.shop_domain == shop_domain))
    if installation is None:
        installation = ShopInstallation(
            shop_domain=shop_domain,
            access_token_encrypted=encrypt_token(access_token),
            refresh_token_encrypted=encrypt_token(refresh_token),
            access_token_expires_at=installed_at + timedelta(seconds=access_lifetime),
            refresh_token_expires_at=installed_at + timedelta(seconds=refresh_lifetime),
            scopes=token_payload.get("scope", ""),
        )
        db.add(installation)
    else:
        installation.access_token_encrypted = encrypt_token(access_token)
        installation.refresh_token_encrypted = encrypt_token(refresh_token)
        installation.access_token_expires_at = installed_at + timedelta(seconds=access_lifetime)
        installation.refresh_token_expires_at = installed_at + timedelta(seconds=refresh_lifetime)
        installation.scopes = token_payload.get("scope", "")
        installation.installed_at = installed_at
    db.commit()
    return RedirectResponse("/?shopify_installed=1", status_code=303)


@router.get("/api/shops")
def shops(request: Request, db: Session = Depends(get_db)):
    require_user(request, db)
    return [{"shop": item.shop_domain, "installed_at": item.installed_at.isoformat() if item.installed_at else None} for item in db.scalars(select(ShopInstallation).order_by(ShopInstallation.shop_domain)).all()]


@router.get("/api/dashboard/stats")
def dashboard_stats(request: Request, db: Session = Depends(get_db)):
    require_user(request, db)
    return {
        "shops": db.scalar(select(func.count()).select_from(ShopInstallation)) or 0,
        "catalog_items": db.scalar(select(func.count()).select_from(SapCatalogItem)) or 0,
        "updated": db.scalar(select(func.count()).select_from(SyncLog).where(SyncLog.status == "Updated")) or 0,
        "not_found": db.scalar(select(func.count()).select_from(SyncLog).where(SyncLog.status == "Not found")) or 0,
        "failed": db.scalar(select(func.count()).select_from(SyncLog).where(SyncLog.status == "Failed")) or 0,
        "shopify_configured": bool(settings.shopify_api_key and settings.shopify_api_secret and len(settings.app_secret_key) >= 32),
        "sap_catalog_configured": bool(settings.sap_base_url and settings.sap_price_endpoint),
        "price_sync_enabled": settings.sap_price_confirmed,
    }


@router.get("/api/shop-currencies")
async def shop_currencies(request: Request, db: Session = Depends(get_db)):
    require_user(request, db)
    installations = db.scalars(select(ShopInstallation).order_by(ShopInstallation.shop_domain)).all()
    response = []
    for installation in installations:
        try:
            pricing = await get_shop_pricing_settings(installation, db=db)
            currency = str(pricing.get("currencyCode") or "").upper()
            error = None
        except Exception as exc:
            currency = ""
            error = str(exc)
        response.append({"shop": installation.shop_domain, "currency": currency, "error": error})
    return {"items": response}


@router.get("/api/catalog")
def catalog(request: Request, q: str = "", db: Session = Depends(get_db)):
    require_user(request, db)
    query = select(SapCatalogItem)
    if q.strip():
        term = f"%{q.strip()}%"
        query = query.where((SapCatalogItem.sku.ilike(term)) | (SapCatalogItem.item_name.ilike(term)))
    rows = db.scalars(query.order_by(SapCatalogItem.sku)).all()
    return [{
        "sku": row.sku,
        "item_name": row.item_name,
        "sap_price": str(row.sap_price),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    } for row in rows]


@router.get("/api/catalog/page")
async def catalog_page_api(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=100),
    q: str = Query(default="", max_length=255),
    match_status: str = Query(default="all", pattern="^(all|found|not_found)$"),
    needs_update: bool = False,
    shop: str = "",
    db: Session = Depends(get_db),
):
    require_user(request, db)
    query = select(SapCatalogItem)
    if q.strip():
        term = f"%{q.strip()}%"
        query = query.where((SapCatalogItem.sku.ilike(term)) | (SapCatalogItem.item_name.ilike(term)))
    variants_by_sku = None
    if match_status != "all" or needs_update:
        if not shop:
            raise HTTPException(status_code=400, detail="Select an installed Shopify store to filter by match status.")
        try:
            shop_domain = normalize_shop_domain(shop)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if db.scalar(select(ShopInstallation.id).where(ShopInstallation.shop_domain == shop_domain)) is None:
            raise HTTPException(status_code=404, detail="This Shopify store is not installed.")
        has_match = exists(select(1).where(
            ShopifySkuCache.shop_domain == shop_domain,
            ShopifySkuCache.sku == SapCatalogItem.sku,
        ))
        if needs_update:
            installation = db.scalar(select(ShopInstallation).where(ShopInstallation.shop_domain == shop_domain))
            # This filter only needs SKU and price. Avoid fetching thousands of
            # Shopify image URLs on every filter change.
            variants = await list_variants(installation, db=db, include_images=False)
            variants_by_sku = {}
            for variant in variants:
                sku = str(variant.get("sku") or "").strip()
                if sku:
                    variants_by_sku.setdefault(sku, []).append(variant)
            all_rows = db.scalars(query.order_by(None)).all()
            skus_to_update = []
            for row in all_rows:
                matches = variants_by_sku.get(row.sku, [])
                if len(matches) != 1 or matches[0].get("price") is None:
                    continue
                sap_price = row.sap_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                shopify_price = Decimal(str(matches[0]["price"])).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                if sap_price != shopify_price:
                    skus_to_update.append(row.sku)
            query = query.where(SapCatalogItem.sku.in_(skus_to_update))
        elif match_status != "all":
            query = query.where(has_match if match_status == "found" else ~has_match)

    total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
    rows = db.scalars(
        query.order_by(SapCatalogItem.sku).offset((page - 1) * page_size).limit(page_size)
    ).all()
    return {
        "items": [{
            "sku": row.sku,
            "item_name": row.item_name,
            "sap_price": str(row.sap_price),
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        } for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "page_count": (total + page_size - 1) // page_size,
    }


@router.post("/api/catalog/refresh")
async def refresh_catalog(request: Request, db: Session = Depends(get_db)):
    require_csrf(request, db)
    try:
        items = await fetch_sap_catalog()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not refresh the SAP catalog: {exc}") from exc
    if not items:
        raise HTTPException(status_code=502, detail="SAP returned no catalog items; the existing catalog was kept unchanged.")
    db.execute(delete(SapCatalogItem))
    db.add_all([
        SapCatalogItem(sku=item["sku"], item_name=item["item_name"], sap_price=item["sap_price"])
        for item in items
    ])
    db.commit()
    return {"count": len(items), "message": f"Loaded {len(items)} items from SAP."}


@router.get("/api/products")
async def products(shop: str, request: Request, db: Session = Depends(get_db)):
    require_user(request, db)
    try:
        shop_domain = normalize_shop_domain(shop)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    installation = db.scalar(select(ShopInstallation).where(ShopInstallation.shop_domain == shop_domain))
    if installation is None:
        raise HTTPException(status_code=404, detail="This Shopify store is not installed.")
    from app.services.shopify_service import list_variants
    try:
        variants = await list_variants(installation, db=db)
        skus = sorted({str(item.get("sku") or "").strip() for item in variants if str(item.get("sku") or "").strip()})
        db.execute(delete(ShopifySkuCache).where(ShopifySkuCache.shop_domain == shop_domain))
        db.add_all([ShopifySkuCache(shop_domain=shop_domain, sku=sku) for sku in skus])
        db.commit()
        return variants
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not load Shopify products: {exc}") from exc


@router.post("/api/sync")
async def manual_sync(payload: SyncInput, request: Request, db: Session = Depends(get_db)):
    require_csrf(request, db)
    try:
        shop_domain = normalize_shop_domain(payload.shop)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    installation = db.scalar(select(ShopInstallation).where(ShopInstallation.shop_domain == shop_domain))
    if installation is None:
        raise HTTPException(status_code=404, detail="This Shopify store is not installed.")
    sku = payload.sku.strip()
    catalog_item = db.get(SapCatalogItem, sku)
    if catalog_item is None:
        raise HTTPException(status_code=404, detail="SKU is not in the saved SAP catalog. Refresh the catalog first.")
    try:
        return await sync_one_sku(db, installation, sku, sap_price=catalog_item.sap_price)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/sync/bulk")
async def manual_bulk_sync(payload: BulkSyncInput, request: Request, db: Session = Depends(get_db)):
    require_csrf(request, db)
    try:
        shop_domain = normalize_shop_domain(payload.shop)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    installation = db.scalar(select(ShopInstallation).where(ShopInstallation.shop_domain == shop_domain))
    if installation is None:
        raise HTTPException(status_code=404, detail="This Shopify store is not installed.")

    skus = list(dict.fromkeys(sku.strip() for sku in payload.skus if sku.strip()))
    if not skus:
        raise HTTPException(status_code=422, detail="Select at least one catalog item.")
    catalog_items = {
        item.sku: item
        for item in db.scalars(select(SapCatalogItem).where(SapCatalogItem.sku.in_(skus))).all()
    }
    try:
        variants = await list_variants(installation, db=db)
    except Exception as exc:
        failed = []
        for sku in skus:
            item = catalog_items.get(sku)
            db.add(SyncLog(
                shop_domain=shop_domain,
                sku=sku,
                sap_price=item.sap_price if item else None,
                status="Failed",
                error_message=f"Could not load Shopify variants: {exc}"[:2000],
            ))
            failed.append({"sku": sku, "status": "Failed", "message": str(exc)})
        db.commit()
        return {"results": failed}

    try:
        shop_pricing = await get_shop_pricing_settings(installation, db=db)
    except Exception as exc:
        shop_pricing = {"_error": str(exc)}

    results = []
    for sku in skus:
        item = catalog_items.get(sku)
        if item is None:
            message = "SKU is not in the saved SAP catalog. Refresh the catalog first."
            db.add(SyncLog(shop_domain=shop_domain, sku=sku, status="Not found", error_message=message))
            db.commit()
            results.append({"sku": sku, "status": "Not found", "message": message})
            continue
        try:
            results.append(await sync_one_sku(db, installation, sku, sap_price=item.sap_price, variants=variants, shop_pricing=shop_pricing))
        except Exception as exc:
            results.append({"sku": sku, "status": "Failed", "sap_price": str(item.sap_price), "message": str(exc)})
    return {"results": results}


@router.get("/api/sync-logs")
def sync_logs(
    request: Request,
    shop: str | None = None,
    limit: int = 250,
    page: int | None = Query(default=None, ge=1),
    page_size: int = Query(default=100, ge=1, le=100),
    db: Session = Depends(get_db),
):
    require_user(request, db)
    query = select(SyncLog)
    if shop:
        shop_domain = normalize_shop_domain(shop)
        query = query.where(SyncLog.shop_domain == shop_domain)
    def serialize(row: SyncLog) -> dict:
        return {
            "shop": row.shop_domain, "sku": row.sku,
            "sap_price": str(row.sap_price) if row.sap_price is not None else None,
            "old_price": str(row.shopify_old_price) if row.shopify_old_price is not None else None,
            "new_price": str(row.shopify_new_price) if row.shopify_new_price is not None else None,
            "status": row.status, "error": row.error_message,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }

    ordered = query.order_by(SyncLog.created_at.desc(), SyncLog.id.desc())
    if page is not None:
        total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
        page_count = max(1, (total + page_size - 1) // page_size)
        page = min(page, page_count)
        rows = db.scalars(ordered.offset((page - 1) * page_size).limit(page_size)).all()
        return {
            "items": [serialize(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "page_count": page_count,
        }
    rows = db.scalars(ordered.limit(max(1, min(limit, 1000)))).all()
    return [serialize(row) for row in rows]


@router.get("/api/cron/price-sync")
async def cron_price_sync(
    shop: str = Query(min_length=1, max_length=255),
    token: str = Query(min_length=1, max_length=512),
    batch_size: int = Query(default=1000, ge=1, le=1000),
    max_seconds: int = Query(default=240, ge=5, le=240),
    db: Session = Depends(get_db),
):
    """Synchronize a resumable batch using a cron token in the URL."""
    expected_token = settings.cron_sync_token
    if not expected_token:
        raise HTTPException(status_code=503, detail="CRON_SYNC_TOKEN is not configured.")
    if not hmac.compare_digest(token, expected_token):
        raise HTTPException(status_code=401, detail="A valid cron token is required.")

    try:
        shop_domain = normalize_shop_domain(shop)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    installation = db.scalar(select(ShopInstallation).where(ShopInstallation.shop_domain == shop_domain))
    if installation is None:
        raise HTTPException(status_code=404, detail="This Shopify store is not installed.")

    result = await run_price_sync_batch(
        db,
        installation,
        batch_size=batch_size,
        max_seconds=max_seconds,
    )
    logger.info("Scheduled price sync summary: %s", result)
    return result


@router.get("/api/cron/cleanup-logs")
def cron_cleanup_logs(
    token: str = Query(min_length=1, max_length=512),
    db: Session = Depends(get_db),
):
    """Delete sync history older than the admin-configured retention period."""
    expected_token = settings.cron_sync_token
    if not expected_token:
        raise HTTPException(status_code=503, detail="CRON_SYNC_TOKEN is not configured.")
    if not hmac.compare_digest(token, expected_token):
        raise HTTPException(status_code=401, detail="A valid cron token is required.")

    setting = db.get(AdminSetting, "log_retention_days")
    retention_days = int(setting.value) if setting else 2
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    result = db.execute(delete(SyncLog).where(SyncLog.created_at < cutoff))
    db.commit()
    deleted_count = max(result.rowcount or 0, 0)
    logger.info("Cron log cleanup removed %s records older than %s", deleted_count, cutoff.isoformat())
    return {
        "status": "complete",
        "retention_days": retention_days,
        "deleted_count": deleted_count,
        "cutoff": cutoff.isoformat(),
        "message": f"Deleted {deleted_count} sync log records older than {retention_days} days.",
    }
