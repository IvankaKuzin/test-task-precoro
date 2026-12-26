"""Importing Xero expense accounts as options of the Chart of accounts field."""

from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.db import get_connection, CustomFieldOption, Session
from app.xero import get_tenant_id, read_from_xero

ACCOUNTS_URL = get_settings().xero_api_url + "/Accounts"
FIELD_ID = 12  # the Chart of accounts custom field

router = APIRouter()


def get_options(tenant_id):
    with Session() as db:
        query = (
            select(CustomFieldOption)
            .where(CustomFieldOption.field_id == FIELD_ID)
            .order_by(CustomFieldOption.code, CustomFieldOption.name, CustomFieldOption.id)
        )
        if tenant_id:  # None: not connected, show everything we have
            query = query.where(CustomFieldOption.tenant_id == tenant_id)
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


@router.get("/custom-fields/12/options")
def options():
    row = get_connection()
    return [
        {"id": o.id, "account_id": o.xero_account_id, "code": o.code, "name": o.name}
        for o in get_options(row.tenant_id if row else None)
    ]


@router.post("/accounts/import")
def import_from_xero():
    added, changed = import_accounts(get_tenant_id())
    return {"added": added, "updated": changed}
