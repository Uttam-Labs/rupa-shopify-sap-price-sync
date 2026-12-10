import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.shop import ShopInstallation
from app.services.token_crypto import decrypt_token, encrypt_token

SHOP_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9-]*\.myshopify\.com$")


def normalize_shop_domain(shop: str) -> str:
    value = shop.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
    if not SHOP_RE.fullmatch(value):
        raise ValueError("Enter a valid Shopify store domain ending in .myshopify.com")
    return value


def authorization_url(shop: str, state: str) -> str:
    redirect_uri = f"{settings.app_url}/shopify/callback"
    params = {
        "client_id": settings.shopify_api_key,
        "scope": settings.shopify_scopes,
        "redirect_uri": redirect_uri,
        "state": state,
    }
    return f"https://{shop}/admin/oauth/authorize?{urlencode(params)}"


async def exchange_code(shop: str, code: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            f"https://{shop}/admin/oauth/access_token",
            data={
                "client_id": settings.shopify_api_key,
                "client_secret": settings.shopify_api_secret,
                "code": code,
                "expiring": "1",
            },
            headers={"Accept": "application/json"},
        )
        response.raise_for_status()
        return response.json()


def _utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


async def _refresh_token_pair(shop_domain: str, refresh_token: str) -> dict:
    url = f"https://{shop_domain}/admin/oauth/access_token"
    body = {
        "client_id": settings.shopify_api_key,
        "client_secret": settings.shopify_api_secret,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    async with httpx.AsyncClient(timeout=30) as client:
        for attempt in range(2):
            try:
                response = await client.post(url, data=body, headers={"Accept": "application/json"})
                if attempt == 0 and (response.status_code == 429 or response.status_code >= 500):
                    continue
                response.raise_for_status()
                return response.json()
            except (httpx.TimeoutException, httpx.NetworkError):
                if attempt == 1:
                    raise RuntimeError("Shopify token refresh could not connect. The saved refresh token was retained for a safe retry.") from None
        raise RuntimeError("Shopify token refresh failed temporarily. Retry the request.")


async def get_access_token(shop: ShopInstallation, db: Session | None = None, *, force_refresh: bool = False, observed_token: str | None = None) -> str:
    now = datetime.now(timezone.utc)
    initial_expiry = _utc(shop.access_token_expires_at)
    initial_refresh_expiry = _utc(shop.refresh_token_expires_at)
    due_soon = (
        (initial_expiry is not None and initial_expiry <= now + timedelta(minutes=5))
        or (initial_refresh_expiry is not None and initial_refresh_expiry <= now + timedelta(days=7))
    )
    if not force_refresh and not due_soon:
        return decrypt_token(shop.access_token_encrypted)
    if db is None:
        raise RuntimeError("Shopify token is nearing expiry; reconnect the store or retry through an authenticated API request.")

    shop_id = shop.id
    db.commit()
    current = db.scalar(select(ShopInstallation).where(ShopInstallation.id == shop_id).with_for_update())
    if current is None:
        db.rollback()
        raise RuntimeError("Shopify installation was removed. Reinstall the store.")

    # A concurrent request may have rotated the pair while this request waited
    # for the row lock. Use that new pair instead of rotating it again.
    if observed_token and current.access_token_encrypted != observed_token:
        token = decrypt_token(current.access_token_encrypted)
        db.commit()
        return token

    now = datetime.now(timezone.utc)
    access_expiry = _utc(current.access_token_expires_at)
    refresh_expiry = _utc(current.refresh_token_expires_at)
    due_soon = (
        (access_expiry is not None and access_expiry <= now + timedelta(minutes=5))
        or (refresh_expiry is not None and refresh_expiry <= now + timedelta(days=7))
    )
    if not force_refresh and not due_soon:
        token = decrypt_token(current.access_token_encrypted)
        db.commit()
        return token
    if not current.refresh_token_encrypted:
        db.rollback()
        raise RuntimeError("This Shopify store has no refresh token. Reinstall or reconnect it to create an expiring token pair.")
    if refresh_expiry is not None and refresh_expiry <= now:
        db.rollback()
        raise RuntimeError("The Shopify refresh token has expired. Reconnect the store to authorize it again.")

    try:
        payload = await _refresh_token_pair(current.shop_domain, decrypt_token(current.refresh_token_encrypted))
        access_token = payload.get("access_token")
        refresh_token = payload.get("refresh_token")
        expires_in = payload.get("expires_in")
        refresh_expires_in = payload.get("refresh_token_expires_in")
        if not access_token or not refresh_token or not expires_in or not refresh_expires_in:
            raise RuntimeError("Shopify did not return the complete expiring token pair.")
        try:
            access_lifetime = int(expires_in)
            refresh_lifetime = int(refresh_expires_in)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Shopify returned invalid token expiry values.") from exc
        if access_lifetime <= 0 or refresh_lifetime <= 0:
            raise RuntimeError("Shopify returned invalid token expiry values.")
        refreshed_at = datetime.now(timezone.utc)
        current.access_token_encrypted = encrypt_token(access_token)
        current.refresh_token_encrypted = encrypt_token(refresh_token)
        current.access_token_expires_at = refreshed_at + timedelta(seconds=access_lifetime)
        current.refresh_token_expires_at = refreshed_at + timedelta(seconds=refresh_lifetime)
        db.commit()
        return decrypt_token(current.access_token_encrypted)
    except Exception:
        db.rollback()
        raise


async def graphql(shop: ShopInstallation, query: str, variables: dict | None = None, db: Session | None = None) -> dict:
    token = await get_access_token(shop, db)
    url = f"https://{shop.shop_domain}/admin/api/{settings.shopify_api_version}/graphql.json"
    async with httpx.AsyncClient(timeout=45) as client:
        response = await client.post(
            url,
            headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
            json={"query": query, "variables": variables or {}},
        )
        if response.status_code == 401 and db is not None and shop.refresh_token_encrypted:
            token = await get_access_token(shop, db, force_refresh=True, observed_token=shop.access_token_encrypted)
            response = await client.post(
                url,
                headers={"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
                json={"query": query, "variables": variables or {}},
            )
        response.raise_for_status()
        payload = response.json()
    if payload.get("errors"):
        raise RuntimeError("Shopify GraphQL request failed: " + "; ".join(e.get("message", "Unknown error") for e in payload["errors"]))
    return payload.get("data", {})


async def list_variants(
    shop: ShopInstallation,
    db: Session | None = None,
    *,
    include_images: bool = True,
) -> list[dict]:
    product_fields = (
        "id title images(first: 1) { nodes { url altText } } "
        "featuredMedia { preview { image { url altText } } ... on MediaImage { image { url altText } } } "
        "featuredImage { url altText }"
        if include_images
        else "id title"
    )
    query = """
    query ProductVariants($first: Int!, $after: String) {
      productVariants(first: $first, after: $after) {
        edges { cursor node { id title sku price product { PRODUCT_FIELDS } } }
        pageInfo { hasNextPage endCursor }
      }
    }
    """.replace("PRODUCT_FIELDS", product_fields)
    items: list[dict] = []
    cursor = None
    while True:
        data = await graphql(shop, query, {"first": 100, "after": cursor}, db=db)
        connection = data.get("productVariants") or {}
        for edge in connection.get("edges", []):
            node = edge["node"]
            product = node.get("product") or {}
            featured_media = product.get("featuredMedia") or {}
            product_images = (product.get("images") or {}).get("nodes") or []
            featured_image = (
                featured_media.get("image")
                or (featured_media.get("preview") or {}).get("image")
                or product.get("featuredImage")
                or (product_images[0] if product_images else {})
            )
            items.append({
                "variant_id": node["id"], "product_id": product["id"],
                "product_title": product["title"], "variant_title": node["title"],
                "sku": node.get("sku") or "", "price": node.get("price"),
                "product_image": featured_image.get("url"),
                "product_image_alt": featured_image.get("altText") or product["title"],
            })
        page = connection.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        cursor = page.get("endCursor")
    return items


async def get_shop_pricing_settings(shop: ShopInstallation, db: Session | None = None) -> dict:
    data = await graphql(shop, "query ShopPricingSettings { shop { currencyCode } }", db=db)
    result = data.get("shop") or {}
    if not result.get("currencyCode"):
        raise RuntimeError("Shopify did not return the store currency.")
    return result


async def update_variant_price(shop: ShopInstallation, product_id: str, variant_id: str, price: str, db: Session | None = None) -> dict:
    mutation = """
    mutation UpdateVariantPrice($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
      productVariantsBulkUpdate(productId: $productId, variants: $variants) {
        productVariants { id sku price }
        userErrors { field message }
      }
    }
    """
    data = await graphql(shop, mutation, {
        "productId": product_id,
        "variants": [{"id": variant_id, "price": price}],
    }, db=db)
    payload = data["productVariantsBulkUpdate"]
    errors = payload.get("userErrors") or []
    if errors:
        raise RuntimeError("Shopify rejected the price update: " + "; ".join(e.get("message", "Unknown error") for e in errors))
    variants = payload.get("productVariants") or []
    if not variants:
        raise RuntimeError("Shopify returned no updated variant.")
    return variants[0]
