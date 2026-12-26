from datetime import datetime

from sqlalchemy import DateTime, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


class XeroConnection(Base):
    __tablename__ = "xero_connection"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    tenant_id: Mapped[str]
    tenant_name: Mapped[str]
    access_token: Mapped[str | None]  # encrypted
    refresh_token: Mapped[str | None]  # encrypted
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


engine = create_engine(get_settings().database_url)
Session = sessionmaker(engine, expire_on_commit=False)


def get_connection():
    """Returns the saved row, or None."""
    with Session() as db:
        return db.get(XeroConnection, 1)


def save_connection(row):
    with Session.begin() as db:
        db.merge(row)  # inserts the row, or replaces the old one


def delete_connection():
    with Session.begin() as db:
        row = db.get(XeroConnection, 1)
        if row:
            db.delete(row)
