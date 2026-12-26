"""Importing Xero expense accounts as options of the Chart of accounts field."""

import html

from fastapi import APIRouter
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.db import CustomFieldOption, Session
from app.xero import get_tenant_id, read_from_xero

ACCOUNTS_URL = get_settings().xero_accounts_url
FIELD_ID = 12  # the Chart of accounts custom field

router = APIRouter()


def get_options(tenant_id):
    with Session() as db:
        query = (
            select(CustomFieldOption)
            .where(CustomFieldOption.field_id == FIELD_ID, CustomFieldOption.tenant_id == tenant_id)
            .order_by(CustomFieldOption.code, CustomFieldOption.name)
        )
        return db.scalars(query).all()


def import_accounts(tenant_id):
    """Returns the number of added and of changed options."""
    data = read_from_xero(ACCOUNTS_URL, tenant_id)  # all accounts, Xero has no pages here
    accounts = [
        a for a in data["Accounts"]
        if a.get("Status") == "ACTIVE" and a.get("Class") == "EXPENSE"
    ]
    existing = {o.xero_account_id: (o.code, o.name) for o in get_options(tenant_id)}

    added, changed = 0, 0
    with Session.begin() as db:
        for account in accounts:
            fields = {"code": account.get("Code") or None, "name": account["Name"]}
            old = existing.get(account["AccountID"])
            if old is None:
                added += 1
            elif old != (fields["code"], fields["name"]):
                changed += 1
            # inserts a new option, or updates the one linked to this account
            statement = insert(CustomFieldOption).values(
                field_id=FIELD_ID,
                tenant_id=tenant_id,
                xero_account_id=account["AccountID"],
                **fields,
            )
            db.execute(statement.on_conflict_do_update(
                index_elements=["field_id", "tenant_id", "xero_account_id"],
                set_=fields,
            ))
    return added, changed


def accounts_page(tenant_id, message=""):
    rows = "".join(
        f"<tr><td>{o.id}</td><td>{html.escape(o.code or '')}</td><td>{html.escape(o.name)}</td></tr>"
        for o in get_options(tenant_id)
    )
    return f"""
        <p><a href="/">Home</a></p>
        <h1>Chart of accounts</h1>
        {message}
        <form method="post" action="/accounts/import"><button>Import from Xero</button></form>
        <table border="1">
            <tr><th>ID</th><th>Code</th><th>Name</th></tr>
            {rows}
        </table>
    """


@router.get("/accounts", response_class=HTMLResponse)
def accounts():
    return accounts_page(get_tenant_id())


@router.post("/accounts/import", response_class=HTMLResponse)
def import_from_xero():
    tenant_id = get_tenant_id()
    added, changed = import_accounts(tenant_id)
    return accounts_page(tenant_id, f"<p>Added: {added}, updated: {changed}</p>")
