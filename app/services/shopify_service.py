import re
from urllib.parse import urlencode

import httpx

from app.core.config import settings
from app.models.shop import ShopInstallation
from app.services.token_crypto import decrypt_token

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
            json={"client_id": settings.shopify_api_key, "client_secret": settings.shopify_api_secret, "code": code},
        )
        response.raise_for_status()
        return response.json()


async def graphql(shop: ShopInstallation, query: str, variables: dict | None = None) -> dict:
    token = decrypt_token(shop.access_token_encrypted)
    url = f"https://{shop.shop_domain}/admin/api/{settings.shopify_api_version}/graphql.json"
    async with httpx.AsyncClient(timeout=45) as client:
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


async def list_variants(shop: ShopInstallation) -> list[dict]:
    query = """
    query ProductVariants($first: Int!, $after: String) {
      productVariants(first: $first, after: $after) {
        edges { cursor node { id title sku price product { id title } } }
        pageInfo { hasNextPage endCursor }
      }
    }
    """
    items: list[dict] = []
    cursor = None
    while True:
        data = await graphql(shop, query, {"first": 100, "after": cursor})
        connection = data.get("productVariants") or {}
        for edge in connection.get("edges", []):
            node = edge["node"]
            items.append({
                "variant_id": node["id"], "product_id": node["product"]["id"],
                "product_title": node["product"]["title"], "variant_title": node["title"],
                "sku": node.get("sku") or "", "price": node.get("price"),
            })
        page = connection.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        cursor = page.get("endCursor")
    return items


async def update_variant_price(shop: ShopInstallation, product_id: str, variant_id: str, price: str) -> dict:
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
    })
    payload = data["productVariantsBulkUpdate"]
    errors = payload.get("userErrors") or []
    if errors:
        raise RuntimeError("Shopify rejected the price update: " + "; ".join(e.get("message", "Unknown error") for e in errors))
    variants = payload.get("productVariants") or []
    if not variants:
        raise RuntimeError("Shopify returned no updated variant.")
    return variants[0]
