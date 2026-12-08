import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.database.connection import get_db
from app.models.session import LoginSession
from app.models.shop import OAuthState, ShopInstallation
from app.models.sync_log import SyncLog
from app.services.auth_service import SESSION_COOKIE, authenticate_user, create_session, get_current_user, hash_session_token, set_session_cookie
from app.services.shopify_service import authorization_url, exchange_code, normalize_shop_domain
from app.services.sync_service import sync_one_sku
from app.services.token_crypto import encrypt_token

router = APIRouter()
STATIC = Path(__file__).resolve().parents[1] / "static"


class LoginInput(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=1024)


class SyncInput(BaseModel):
    shop: str = Field(min_length=1, max_length=255)
    sku: str = Field(min_length=1, max_length=255)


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


@router.get("/", include_in_schema=False)
def home(request: Request, db: Session = Depends(get_db)):
    return FileResponse(STATIC / ("dashboard.html" if get_current_user(request, db) else "login.html"))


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
    params = dict(request.query_params)
    supplied_hmac = params.pop("hmac", "")
    params.pop("signature", None)
    canonical = "&".join(f"{key}={value}" for key, value in sorted(params.items()))
    expected_hmac = hmac.new(settings.shopify_api_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    if not supplied_hmac or not hmac.compare_digest(supplied_hmac, expected_hmac):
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
    if not access_token:
        db.commit()
        raise HTTPException(status_code=502, detail="Shopify did not return an access token.")
    installation = db.scalar(select(ShopInstallation).where(ShopInstallation.shop_domain == shop_domain))
    if installation is None:
        installation = ShopInstallation(shop_domain=shop_domain, access_token_encrypted=encrypt_token(access_token), scopes=token_payload.get("scope", ""))
        db.add(installation)
    else:
        installation.access_token_encrypted = encrypt_token(access_token)
        installation.scopes = token_payload.get("scope", "")
        installation.installed_at = datetime.now(timezone.utc)
    db.commit()
    return RedirectResponse("/login?shopify_installed=1", status_code=303)


@router.get("/api/shops")
def shops(request: Request, db: Session = Depends(get_db)):
    require_user(request, db)
    return [{"shop": item.shop_domain, "installed_at": item.installed_at.isoformat() if item.installed_at else None} for item in db.scalars(select(ShopInstallation).order_by(ShopInstallation.shop_domain)).all()]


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
        return await list_variants(installation)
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
    try:
        return await sync_one_sku(db, installation, sku)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/sync-logs")
def sync_logs(shop: str, request: Request, limit: int = 100, db: Session = Depends(get_db)):
    require_user(request, db)
    shop_domain = normalize_shop_domain(shop)
    rows = db.scalars(select(SyncLog).where(SyncLog.shop_domain == shop_domain).order_by(SyncLog.created_at.desc()).limit(max(1, min(limit, 250)))).all()
    return [{
        "sku": row.sku, "sap_price": str(row.sap_price) if row.sap_price is not None else None,
        "old_price": str(row.shopify_old_price) if row.shopify_old_price is not None else None,
        "new_price": str(row.shopify_new_price) if row.shopify_new_price is not None else None,
        "status": row.status, "error": row.error_message,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    } for row in rows]
