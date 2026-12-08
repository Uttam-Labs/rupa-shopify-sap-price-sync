from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.routes import router
from app.core.config import settings
from app.database.connection import Base, engine
from app.models import session as _session_model  # noqa: F401
from app.models import shop as _shop_model  # noqa: F401
from app.models import sync_log as _sync_log_model  # noqa: F401
from app.models import user as _user_model  # noqa: F401
from app.models import catalog_item as _catalog_item_model  # noqa: F401


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Create new application tables on first start; existing tables are left intact.
    Base.metadata.create_all(bind=engine)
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
