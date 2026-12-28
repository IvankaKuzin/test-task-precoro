"""Importing suppliers from Xero contacts."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.db import Supplier
from app.deps import Config, Sessions, Tokens, Xero

PAGE_SIZE = 100
IDS_PER_REQUEST = 50  # keeps the URL short

router = APIRouter()


def supplier_fields(contact):
    # Xero leaves out empty fields or sends "", we save None
    return {
        "name": contact["Name"],
        "email": contact.get("EmailAddress") or None,
        "tax_number": contact.get("TaxNumber") or None,
        "default_currency": contact.get("DefaultCurrency") or None,
    }


class SupplierService:
    def __init__(self, sessions, xero, api_url):
        self.sessions = sessions
        self.xero = xero
        self.url = api_url + "/Contacts"

    def get_suppliers(self, tenant_id):
        with self.sessions() as db:
            query = select(Supplier).order_by(Supplier.name, Supplier.id)
            if tenant_id:  # None: not connected, show everything we have
                query = query.where(Supplier.tenant_id == tenant_id)
            return db.scalars(query).all()

    def get_contacts_page(self, tenant_id, page):
        """Returns one page of active contacts and the number of pages."""
        data = self.xero.read_from_xero(self.url, tenant_id, {
            "where": 'ContactStatus=="ACTIVE"',
            "order": "Name",
            "page": page,
            "pageSize": PAGE_SIZE,
        })
        return data["Contacts"], data["pagination"]["pageCount"]

    def get_contacts_by_ids(self, tenant_id, contact_ids):
        """Returns {ContactID: contact}, archived contacts included."""
        contacts = {}
        for start in range(0, len(contact_ids), IDS_PER_REQUEST):
            data = self.xero.read_from_xero(self.url, tenant_id, {
                "IDs": ",".join(contact_ids[start:start + IDS_PER_REQUEST]),
                "includeArchived": "true",
                "page": 1,  # with a page number Xero returns all the fields
            })
            for contact in data["Contacts"]:
                contacts[contact["ContactID"]] = contact
        return contacts

    def import_contacts(self, tenant_id, contact_ids):
        """Returns {contact_id: status}."""
        contact_ids = list(dict.fromkeys(contact_ids))  # removes repeats
        existing = {s.xero_contact_id for s in self.get_suppliers(tenant_id)}
        contacts = self.get_contacts_by_ids(tenant_id, contact_ids)  # also checks we still have access

        results = {}
        with self.sessions.begin() as db:
            for contact_id in contact_ids:
                if contact_id in existing:
                    results[contact_id] = "already_imported"
                    continue
                contact = contacts.get(contact_id)
                if contact is None or contact["ContactStatus"] != "ACTIVE":
                    results[contact_id] = "not_found"
                    continue
                # does nothing if another request has just imported this contact
                statement = (
                    insert(Supplier)
                    .values(tenant_id=tenant_id, xero_contact_id=contact_id, **supplier_fields(contact))
                    .on_conflict_do_nothing(index_elements=["tenant_id", "xero_contact_id"])
                    .returning(Supplier.id)
                )
                added = db.scalar(statement) is not None
                results[contact_id] = "imported" if added else "already_imported"
        return results

    def refresh_suppliers(self, tenant_id):
        """Returns the number of changed suppliers and the names not found in Xero."""
        contact_ids = [s.xero_contact_id for s in self.get_suppliers(tenant_id)]
        contacts = self.get_contacts_by_ids(tenant_id, contact_ids)

        changed, not_found = 0, []
        with self.sessions.begin() as db:
            query = select(Supplier).where(Supplier.tenant_id == tenant_id)
            for supplier in db.scalars(query):
                if supplier.xero_contact_id not in contact_ids:
                    continue  # imported after we asked Xero
                contact = contacts.get(supplier.xero_contact_id)
                if contact is None:
                    not_found.append(supplier.name)  # we keep our copy
                    continue
                fields = supplier_fields(contact)
                if any(getattr(supplier, key) != value for key, value in fields.items()):
                    changed += 1
                    for key, value in fields.items():
                        setattr(supplier, key, value)
        return changed, not_found


def get_supplier_service(sessions: Sessions, xero: Xero, settings: Config):
    return SupplierService(sessions, xero, settings.xero_api_url)


Suppliers = Annotated[SupplierService, Depends(get_supplier_service)]


class ImportRequest(BaseModel):
    contact_ids: list[UUID]


@router.get("/suppliers")
def suppliers(service: Suppliers, tokens: Tokens):
    row = tokens.connection()
    return [
        {"id": s.id, "contact_id": s.xero_contact_id, "name": s.name, "email": s.email,
         "tax_number": s.tax_number, "currency": s.default_currency}
        for s in service.get_suppliers(row.tenant_id if row else None)
    ]


@router.get("/suppliers/contacts")
def contacts(service: Suppliers, tokens: Tokens, page: Annotated[int, Query(ge=1)] = 1):
    tenant_id = tokens.tenant_id()
    found, page_count = service.get_contacts_page(tenant_id, page)
    imported = {s.xero_contact_id for s in service.get_suppliers(tenant_id)}
    return {
        "contacts": [
            {"contact_id": c["ContactID"], "name": c["Name"], "imported": c["ContactID"] in imported}
            for c in found
        ],
        "has_more": page < page_count,
    }


@router.post("/suppliers/import")
def import_suppliers(body: ImportRequest, service: Suppliers, tokens: Tokens):
    results = service.import_contacts(tokens.tenant_id(), [str(i) for i in body.contact_ids])
    return {"results": [{"contact_id": i, "status": s} for i, s in results.items()]}


@router.post("/suppliers/refresh")
def refresh(service: Suppliers, tokens: Tokens):
    changed, not_found = service.refresh_suppliers(tokens.tenant_id())
    return {"updated": changed, "not_found": not_found}
