from decimal import Decimal, InvalidOperation
from urllib.parse import urljoin, urlparse

import httpx

from app.core.config import settings


def _records(payload):
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        raise ValueError("SAP returned an unexpected JSON shape.")
    if isinstance(payload.get("value"), list):
        return payload["value"]
    d = payload.get("d")
    if isinstance(d, dict) and isinstance(d.get("results"), list):
        return d["results"]
    if isinstance(d, list):
        return d
    if isinstance(payload.get("results"), list):
        return payload["results"]
    if isinstance(payload.get("data"), list):
        return payload["data"]
    raise ValueError("SAP response did not contain an OData value/results list.")


def _next_link(payload):
    if not isinstance(payload, dict):
        return None
    if payload.get("@odata.nextLink"):
        return payload["@odata.nextLink"]
    d = payload.get("d")
    if isinstance(d, dict):
        return d.get("__next")
    return None


def _endpoint_url() -> str:
    if not settings.sap_base_url or not settings.sap_price_endpoint:
        raise RuntimeError("SAP_BASE_URL and SAP_PRICE_ENDPOINT must be configured first.")
    base = settings.sap_base_url.strip().rstrip("/")
    parsed_base = urlparse(base)
    if parsed_base.scheme not in {"http", "https"} or not parsed_base.netloc:
        raise RuntimeError("SAP_BASE_URL must be a full URL with a host, such as http://182.75.250.216:8000.")
    endpoint = settings.sap_price_endpoint
    url = endpoint if endpoint.lower().startswith(("http://", "https://")) else urljoin(base + "/", endpoint.lstrip("/"))
    parsed_url = urlparse(url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        raise RuntimeError("SAP_PRICE_ENDPOINT must be a valid absolute URL or a path relative to SAP_BASE_URL.")
    return url


async def fetch_sap_catalog() -> list[dict]:
    url = _endpoint_url()
    auth = (settings.sap_username, settings.sap_password) if settings.sap_auth_type == "basic" and settings.sap_username else None
    headers = {"Accept": "application/json"}
    if settings.sap_auth_type == "bearer" and settings.sap_password:
        headers["Authorization"] = f"Bearer {settings.sap_password}"
    elif settings.sap_auth_type not in {"basic", "bearer"}:
        raise RuntimeError("SAP_AUTH_TYPE must be 'basic' or 'bearer'.")
    initial_origin = urlparse(url)
    records = []
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        next_url = url
        page_count = 0
        while next_url:
            page_count += 1
            if page_count > 1000:
                raise ValueError("SAP catalog exceeded the 1,000-page safety limit.")
            response = await client.get(next_url, auth=auth, headers=headers)
            response.raise_for_status()
            payload = response.json()
            records.extend(_records(payload))
            next_value = _next_link(payload)
            next_url = urljoin(next_url, next_value) if next_value else None
            if next_url:
                next_origin = urlparse(next_url)
                if (next_origin.scheme, next_origin.netloc) != (initial_origin.scheme, initial_origin.netloc):
                    raise ValueError("SAP OData nextLink pointed to a different host; pagination was stopped.")

    by_sku: dict[str, dict] = {}
    for row in records:
        sku = str(row.get(settings.sap_sku_field, "") or "").strip()
        if not sku:
            continue
        raw = row.get(settings.sap_price_field)
        try:
            price = Decimal(str(raw).strip())
        except (InvalidOperation, AttributeError):
            raise ValueError(f"SAP price for SKU {sku} is not a valid decimal.") from None
        if not price.is_finite() or price < 0:
            raise ValueError(f"SAP price for SKU {sku} must be a finite, non-negative number.")
        item_name = str(row.get(settings.sap_name_field, "") or sku).strip() or sku
        item = {"sku": sku, "item_name": item_name[:512], "sap_price": price}
        previous = by_sku.get(sku)
        if previous and previous["sap_price"] != price:
            raise ValueError(f"SAP returned conflicting prices for SKU {sku}.")
        by_sku[sku] = item
    return list(by_sku.values())


async def fetch_price_for_sku(sku: str) -> Decimal:
    matches = [item for item in await fetch_sap_catalog() if item["sku"] == sku]
    if not matches:
        raise LookupError(f"SKU {sku} was not found in SAP.")
    return matches[0]["sap_price"]
