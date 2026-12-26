from datetime import datetime

from sqlalchemy import DateTime, UniqueConstraint, create_engine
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


class Supplier(Base):
    __tablename__ = "supplier"
    # one supplier per Xero contact, so nothing is imported twice
    __table_args__ = (UniqueConstraint("tenant_id", "xero_contact_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)  # our own ID
    tenant_id: Mapped[str]  # the Xero organisation it came from
    xero_contact_id: Mapped[str]
    name: Mapped[str]
    email: Mapped[str | None]
    tax_number: Mapped[str | None]
    default_currency: Mapped[str | None]


class CustomFieldOption(Base):
    __tablename__ = "custom_field_option"
    # one option per Xero account in a field
    __table_args__ = (UniqueConstraint("field_id", "tenant_id", "xero_account_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)  # our own ID
    field_id: Mapped[int]
    tenant_id: Mapped[str]
    xero_account_id: Mapped[str]
    code: Mapped[str | None]
    name: Mapped[str]


class BillLink(Base):
    """Which Xero bill a Precoro invoice became."""

    __tablename__ = "bill_link"

    tenant_id: Mapped[str] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)  # Precoro's ID
    xero_invoice_id: Mapped[str]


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
