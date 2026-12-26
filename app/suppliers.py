"""Importing suppliers from Xero contacts."""

import html
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Form, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.db import Session, Supplier
from app.xero import get_tenant_id, read_from_xero

CONTACTS_URL = get_settings().xero_contacts_url
PAGE_SIZE = 100
IDS_PER_REQUEST = 50  # keeps the URL short

router = APIRouter()


def get_suppliers(tenant_id):
    with Session() as db:
        query = select(Supplier).where(Supplier.tenant_id == tenant_id).order_by(Supplier.name)
        return db.scalars(query).all()


def get_contacts_page(tenant_id, page):
    """Returns one page of active contacts and the number of pages."""
    data = read_from_xero(CONTACTS_URL, tenant_id, {
        "where": 'ContactStatus=="ACTIVE"',
        "order": "Name",
        "page": page,
        "pageSize": PAGE_SIZE,
    })
    return data["Contacts"], data["pagination"]["pageCount"]


def get_contacts_by_ids(tenant_id, contact_ids):
    """Returns {ContactID: contact}, archived contacts included."""
    contacts = {}
    for start in range(0, len(contact_ids), IDS_PER_REQUEST):
        data = read_from_xero(CONTACTS_URL, tenant_id, {
            "IDs": ",".join(contact_ids[start:start + IDS_PER_REQUEST]),
            "includeArchived": "true",
            "page": 1,  # with a page number Xero returns all the fields
        })
        for contact in data["Contacts"]:
            contacts[contact["ContactID"]] = contact
    return contacts


def supplier_fields(contact):
    # Xero leaves out empty fields or sends "", we save None
    return {
        "name": contact["Name"],
        "email": contact.get("EmailAddress") or None,
        "tax_number": contact.get("TaxNumber") or None,
        "default_currency": contact.get("DefaultCurrency") or None,
    }


def import_contacts(tenant_id, contact_ids):
    """Returns three lists: imported names, already imported names, IDs not found."""
    contact_ids = list(dict.fromkeys(contact_ids))  # removes repeats
    existing = {s.xero_contact_id: s.name for s in get_suppliers(tenant_id)}
    already = [existing[i] for i in contact_ids if i in existing]
    new_ids = [i for i in contact_ids if i not in existing]
    contacts = get_contacts_by_ids(tenant_id, new_ids)

    imported, not_found = [], []
    with Session.begin() as db:
        for contact_id in new_ids:
            contact = contacts.get(contact_id)
            if contact is None or contact["ContactStatus"] != "ACTIVE":
                not_found.append(contact_id)
                continue
            fields = supplier_fields(contact)
            # does nothing if another request has just imported this contact
            statement = (
                insert(Supplier)
                .values(tenant_id=tenant_id, xero_contact_id=contact_id, **fields)
                .on_conflict_do_nothing(index_elements=["tenant_id", "xero_contact_id"])
                .returning(Supplier.id)
            )
            added = db.scalar(statement) is not None
            (imported if added else already).append(fields["name"])
    return imported, already, not_found


def refresh_suppliers(tenant_id):
    """Returns the number of changed suppliers and the names not found in Xero."""
    contact_ids = [s.xero_contact_id for s in get_suppliers(tenant_id)]
    contacts = get_contacts_by_ids(tenant_id, contact_ids)

    changed, not_found = 0, []
    with Session.begin() as db:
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


def suppliers_page(tenant_id, message=""):
    rows = "".join(
        f"<tr><td>{s.id}</td><td>{html.escape(s.name)}</td>"
        f"<td>{html.escape(s.email or '')}</td>"
        f"<td>{html.escape(s.tax_number or '')}</td>"
        f"<td>{html.escape(s.default_currency or '')}</td></tr>"
        for s in get_suppliers(tenant_id)
    )
    return f"""
        <p><a href="/">Home</a> | <a href="/xero/contacts">Import from Xero</a></p>
        <h1>Suppliers</h1>
        {message}
        <form method="post" action="/suppliers/refresh"><button>Update from Xero</button></form>
        <table border="1">
            <tr><th>ID</th><th>Name</th><th>Email</th><th>Tax number</th><th>Currency</th></tr>
            {rows}
        </table>
    """


@router.get("/suppliers", response_class=HTMLResponse)
def suppliers():
    return suppliers_page(get_tenant_id())


@router.get("/xero/contacts", response_class=HTMLResponse)
def contacts(page: Annotated[int, Query(ge=1)] = 1):
    tenant_id = get_tenant_id()
    contacts, page_count = get_contacts_page(tenant_id, page)
    imported = {s.xero_contact_id for s in get_suppliers(tenant_id)}

    items = ""
    for contact in contacts:
        name = html.escape(contact["Name"])
        if contact["ContactID"] in imported:
            items += f"<li>{name} (already imported)</li>"
        else:
            value = html.escape(contact["ContactID"])
            items += f'<li><label><input type="checkbox" name="contact_id" value="{value}"> {name}</label></li>'

    links = []
    if page > 1:
        links.append(f'<a href="/xero/contacts?page={page - 1}">Previous</a>')
    if page < page_count:
        links.append(f'<a href="/xero/contacts?page={page + 1}">Next</a>')

    return f"""
        <p><a href="/">Home</a> | <a href="/suppliers">Suppliers</a></p>
        <h1>Xero contacts</h1>
        <form method="post" action="/suppliers/import">
            <ul>{items}</ul>
            <button>Import selected</button>
        </form>
        <p>Page {page} of {max(page_count, 1)} {" ".join(links)}</p>
    """


@router.post("/suppliers/import", response_class=HTMLResponse)
def import_suppliers(contact_id: Annotated[list[UUID], Form()] = []):
    tenant_id = get_tenant_id()
    imported, already, not_found = import_contacts(tenant_id, [str(i) for i in contact_id])

    message = f"<p>Imported: {len(imported)}</p>"
    if already:
        message += f"<p>Already imported: {html.escape(', '.join(already))}</p>"
    if not_found:
        message += f"<p>Not found among active contacts: {', '.join(not_found)}</p>"
    return suppliers_page(tenant_id, message)


@router.post("/suppliers/refresh", response_class=HTMLResponse)
def refresh():
    tenant_id = get_tenant_id()
    changed, not_found = refresh_suppliers(tenant_id)

    message = f"<p>Updated: {changed}</p>"
    if not_found:
        message += f"<p>No longer found in Xero: {html.escape(', '.join(not_found))}</p>"
    return suppliers_page(tenant_id, message)
