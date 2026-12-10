from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import inspect
from sqlalchemy.types import DateTime, String

from app.api.routes import router
from app.core.config import settings
from app.database.connection import Base, engine
from app.models import session as _session_model  # noqa: F401
from app.models import shop as _shop_model  # noqa: F401
from app.models import sync_log as _sync_log_model  # noqa: F401
from app.models import user as _user_model  # noqa: F401
from app.models import catalog_item as _catalog_item_model  # noqa: F401
from app.models import shopify_sku_cache as _shopify_sku_cache_model  # noqa: F401
from app.models import auto_sync_state as _auto_sync_state_model  # noqa: F401
from app.models import admin_setting as _admin_setting_model  # noqa: F401


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Create new application tables on first start; existing tables are left intact.
    Base.metadata.create_all(bind=engine)
    # create_all doesn't alter an existing table. Add the expiring-token fields
    # safely so existing Neon/Postgres installations can migrate on deployment.
    with engine.begin() as connection:
        columns = {column["name"] for column in inspect(connection).get_columns("shop_installations")}
        additions = {
            "refresh_token_encrypted": String(2048),
            "access_token_expires_at": DateTime(timezone=True),
            "refresh_token_expires_at": DateTime(timezone=True),
        }
        for name, column_type in additions.items():
            if name in columns:
                continue
            sql_type = column_type.compile(dialect=engine.dialect)
            if engine.dialect.name == "postgresql":
                connection.exec_driver_sql(
                    f'ALTER TABLE shop_installations ADD COLUMN IF NOT EXISTS "{name}" {sql_type}'
                )
            else:
                connection.exec_driver_sql(
                    f'ALTER TABLE shop_installations ADD COLUMN "{name}" {sql_type}'
                )
    yield


app = FastAPI(
    title=settings.app_name,
    description="RUPA SAP to Shopify price synchronization app",
    version=settings.app_version,
    debug=settings.debug,
    lifespan=lifespan,
)
app.include_router(router)


@app.middleware("http")
async def prevent_private_page_caching(request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.get("/health")
def health_check():
    return {"status": "healthy"}
