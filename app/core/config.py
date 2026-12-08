import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    app_name: str = os.getenv("APP_NAME", "RUPA SAP Shopify Price Sync")
    app_version: str = os.getenv("APP_VERSION", "0.1.0")
    debug: bool = os.getenv("DEBUG", "false").strip().lower() == "true"
    app_secret_key: str = os.getenv("APP_SECRET_KEY", "")
    app_url: str = os.getenv("APP_URL", "http://127.0.0.1:8000").rstrip("/")

    database_host: str = os.getenv("DB_HOST", "localhost")
    database_port: int = int(os.getenv("DB_PORT", "5433"))
    database_name: str = os.getenv("DB_NAME", "rupa_price_sync")
    database_user: str = os.getenv("DB_USER", "postgres")
    database_password: str = os.getenv("DB_PASSWORD", "")
    database_url: str = (
        os.getenv("DATABASE_URL", "")
        or os.getenv("POSTGRES_URL", "")
        or os.getenv("POSTGRES_PRISMA_URL", "")
    )

    shopify_api_key: str = os.getenv("SHOPIFY_API_KEY", "")
    shopify_api_secret: str = os.getenv("SHOPIFY_API_SECRET", "")
    shopify_api_version: str = os.getenv("SHOPIFY_API_VERSION", "2026-10")
    shopify_scopes: str = os.getenv("SHOPIFY_SCOPES", "read_products,write_products")

    sap_base_url: str = os.getenv("SAP_BASE_URL", "")
    sap_username: str = os.getenv("SAP_USERNAME", "")
    sap_password: str = os.getenv("SAP_PASSWORD", "")
    sap_auth_type: str = os.getenv("SAP_AUTH_TYPE", "basic").strip().lower()
    sap_price_endpoint: str = os.getenv("SAP_PRICE_ENDPOINT", "")
    sap_sku_field: str = os.getenv("SAP_SKU_FIELD", "Matnr")
    sap_price_field: str = os.getenv("SAP_PRICE_FIELD", "Rate")
    sap_price_confirmed: bool = os.getenv("SAP_PRICE_CONFIRMED", "false").strip().lower() == "true"


settings = Settings()
