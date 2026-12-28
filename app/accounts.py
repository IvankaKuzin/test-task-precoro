"""Importing Xero expense accounts as options of the Chart of accounts field."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.db import CustomFieldOption
from app.deps import Config, Sessions, Tokens, Xero

FIELD_ID = 12  # the Chart of accounts custom field

router = APIRouter()


class AccountService:
    def __init__(self, sessions, xero, api_url):
        self.sessions = sessions
        self.xero = xero
        self.url = api_url + "/Accounts"

    def get_options(self, tenant_id):
        with self.sessions() as db:
            query = (
                select(CustomFieldOption)
                .where(CustomFieldOption.field_id == FIELD_ID)
                .order_by(CustomFieldOption.code, CustomFieldOption.name, CustomFieldOption.id)
            )
            if tenant_id:  # None: not connected, show everything we have
                query = query.where(CustomFieldOption.tenant_id == tenant_id)
            return db.scalars(query).all()

    def import_accounts(self, tenant_id):
        """Returns the number of added and of changed options."""
        data = self.xero.read_from_xero(self.url, tenant_id)  # all accounts, Xero has no pages here
        accounts = [
            a for a in data["Accounts"]
            if a.get("Status") == "ACTIVE" and a.get("Class") == "EXPENSE"
        ]
        existing = {o.xero_account_id: (o.code, o.name) for o in self.get_options(tenant_id)}

        added, changed = 0, 0
        with self.sessions.begin() as db:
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


def get_account_service(sessions: Sessions, xero: Xero, settings: Config):
    return AccountService(sessions, xero, settings.xero_api_url)


Accounts = Annotated[AccountService, Depends(get_account_service)]


@router.get("/custom-fields/12/options")
def options(service: Accounts, tokens: Tokens):
    row = tokens.connection()
    return [
        {"id": o.id, "account_id": o.xero_account_id, "code": o.code, "name": o.name}
        for o in service.get_options(row.tenant_id if row else None)
    ]


@router.post("/accounts/import")
def import_from_xero(service: Accounts, tokens: Tokens):
    added, changed = service.import_accounts(tokens.tenant_id())
    return {"added": added, "updated": changed}
