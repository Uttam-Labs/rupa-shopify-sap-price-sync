from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.connection import Base


class SapCatalogItem(Base):
    __tablename__ = "sap_catalog_items"

    sku: Mapped[str] = mapped_column(String(255), primary_key=True)
    item_name: Mapped[str] = mapped_column(String(512), nullable=False)
    sap_price: Mapped[Decimal] = mapped_column(Numeric(18, 4), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
