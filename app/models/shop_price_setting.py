from datetime import datetime
from decimal import Decimal

from sqlalchemy import DateTime, ForeignKey, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.connection import Base


class ShopPriceSetting(Base):
    __tablename__ = "shop_price_settings"

    shop_domain: Mapped[str] = mapped_column(
        String(255), ForeignKey("shop_installations.shop_domain", ondelete="CASCADE"), primary_key=True
    )
    inr_to_shop_rate: Mapped[Decimal] = mapped_column(Numeric(20, 10), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
