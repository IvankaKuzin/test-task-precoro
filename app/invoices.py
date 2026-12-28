"""Sending Precoro invoices to Xero as bills."""

import hashlib
import json
import time
import uuid
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session as BoundSession

from app.accounts import FIELD_ID
from app.db import BillLink, CustomFieldOption, SendAttempt, Supplier, XeroConnection
from app.deps import Config, Sessions, Tokens, Xero
from app.xero import XeroError

GONE = ("VOIDED", "DELETED")  # Xero never changes such a bill again
NOT_GONE = "DRAFT,SUBMITTED,AUTHORISED,PAID"
WRITE_TRIES = 3  # when Xero answers 500
NO_RESULT = "No result was recorded for this attempt."


def record_invalid_request(sessions, body, errors):
    """Keeps a failed attempt for an invoice we could not even read."""
    if not isinstance(body, dict) or body.get("entity_type") != "invoice":
        return
    invoice_id = body.get("id")
    if type(invoice_id) is not int or not 0 < invoice_id < 2**31:
        return  # we can't tell which invoice this is
    with sessions() as db:
        row = db.get(XeroConnection, 1)
    messages = [
        ".".join(str(part) for part in error["loc"][1:]) + ": " + error["msg"]
        for error in errors
    ]
    with sessions.begin() as db:
        db.add(SendAttempt(
            tenant_id=row.tenant_id if row else None, invoice_id=invoice_id,
            outcome="failed", messages=messages,
        ))


class RecordingRoute(APIRoute):
    """Records requests to send an invoice that fail validation."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as error:
                if request.url.path == "/invoices/send":
                    try:
                        body = await request.json()
                    except ValueError:
                        body = None
                    sessions = request.app.state.sessions
                    await run_in_threadpool(
                        record_invalid_request, sessions, body, error.errors()
                    )
                raise

        return handle


router = APIRouter(route_class=RecordingRoute)

# the text is sent exactly as pasted, so amounts stay exact
PAGE = """
<!doctype html>
<meta charset="utf-8">
<title>Invoices</title>
<p><a href="/">Home</a></p>
<h1>Send an invoice to Xero</h1>
<p><label for="invoice">Precoro invoice (JSON)</label></p>
<textarea id="invoice" rows="25" cols="90" spellcheck="false"></textarea>
<p><label><input type="checkbox" id="replace">
  If the bill was voided or deleted in Xero, create a new one</label></p>
<p><button id="send">Send to Xero</button></p>
<pre id="result" style="white-space: pre-wrap"></pre>
<script>
  const button = document.getElementById("send");
  const result = document.getElementById("result");

  button.onclick = async () => {
    button.disabled = true;  // no double sends
    result.textContent = "Sending...";
    try {
      const replace = document.getElementById("replace").checked;
      const response = await fetch("/invoices/send?replace_voided=" + replace, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: document.getElementById("invoice").value,
      });
      const data = await response.json();
      result.textContent = JSON.stringify(data, null, 2);
    } catch {
      result.textContent = "No answer from the app. Please try again.";
    }
    button.disabled = false;
  };
</script>
"""

Amount = Annotated[Decimal, Field(max_digits=15)]
PgId = Annotated[int, Field(gt=0, lt=2**31)]  # fits a Postgres integer


class CustomFieldValue(BaseModel):
    custom_field_id: int
    option_id: PgId | None = None


class Item(BaseModel):
    name: str
    description: str | None = None
    quantity: Amount
    price: Amount
    custom_fields: list[CustomFieldValue] = []

    @field_validator("quantity", "price")
    @classmethod
    def at_most_four_decimals(cls, value):
        # Xero would silently round anything longer
        if value != round(value, 4):
            raise ValueError("Xero keeps at most 4 decimal places")
        return value


class Invoice(BaseModel):
    """A Precoro invoice. Fields we don't use are ignored."""

    entity_type: Literal["invoice"]
    id: PgId
    idn: str
    supplier_id: PgId | None = None
    invoice_number: str | None = None
    currency: str
    issue_date: date
    due_date: date
    url: str | None = None
    sum: Amount
    items: list[Item] = Field(min_length=1)


def build_bill(invoice, contact_id, account_ids):
    """Turns the invoice into a Xero bill. Amounts go as strings, so they stay exact."""
    bill = {
        "Type": "ACCPAY",
        "Status": "AUTHORISED",  # approved, waiting for payment
        "Contact": {"ContactID": contact_id},
        "InvoiceNumber": invoice.invoice_number or invoice.idn,
        "CurrencyCode": invoice.currency,
        "Date": invoice.issue_date.isoformat(),
        "DueDate": invoice.due_date.isoformat(),
        "LineAmountTypes": "NoTax",
        "LineItems": [
            {
                # a Xero line has no name, only a description
                "Description": "\n".join(filter(None, [item.name, item.description])),
                "Quantity": format(item.quantity, "f"),
                "UnitAmount": format(item.price, "f"),
                "AccountID": account_id,
            }
            for item, account_id in zip(invoice.items, account_ids, strict=True)
        ],
    }
    if invoice.url:
        bill["Url"] = invoice.url
    return bill


def idempotency_key(tenant_id, invoice_id, bill, replaced, error_answers):
    """The same new bill gets the same key, so a quick retry can't create it twice.

    Xero also keeps error answers under a key, so after one we need a new key.
    """
    text = json.dumps([tenant_id, invoice_id, bill, replaced, error_answers], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


@contextmanager
def invoice_lock(engine, tenant_id, invoice_id):
    """One send of an invoice at a time. Yields a session that may commit while locked."""
    lock = func.hashtextextended(f"{tenant_id}:{invoice_id}", 0)
    with engine.connect() as connection:
        connection.execute(select(func.pg_advisory_lock(lock)))
        connection.commit()
        try:
            with BoundSession(connection, expire_on_commit=False) as db:
                yield db
        finally:
            connection.rollback()
            connection.execute(select(func.pg_advisory_unlock(lock)))
            connection.commit()


def earlier_attempts(db, attempt):
    query = select(SendAttempt).where(
        SendAttempt.tenant_id == attempt.tenant_id,
        SendAttempt.invoice_id == attempt.invoice_id,
        SendAttempt.id != attempt.id,
    )
    return db.scalars(query).all()


def save_link(db, tenant_id, invoice_id, xero_invoice_id):
    return db.merge(BillLink(
        tenant_id=tenant_id, invoice_id=invoice_id, xero_invoice_id=xero_invoice_id,
    ))


def error_list(error):
    """Returns the reasons in an HTTPException as a list of texts."""
    if isinstance(error, XeroError):
        return error.errors
    if isinstance(error.detail, dict):
        return error.detail.get("missing") or [error.detail["message"]]
    return [error.detail]


def check_total(xero_total, precoro_sum):
    difference = xero_total - precoro_sum
    result = {
        "xero": str(xero_total),
        "precoro": str(precoro_sum),
        "difference": str(difference),
        "matches": difference == 0,
    }
    if difference:
        result["warning"] = (
            f"The bill is saved, but Xero's total {xero_total} "
            f"differs from Precoro's sum {precoro_sum} by {difference}."
        )
    return result


class InvoiceService:
    def __init__(self, sessions, lock_engine, tokens, xero, api_url):
        self.sessions = sessions
        self.lock_engine = lock_engine
        self.tokens = tokens
        self.xero = xero
        self.url = api_url + "/Invoices"

    def find_links(self, invoice, tenant_id):
        """Returns the ContactID and one AccountID per item.

        Raises 422 with everything that is missing.
        """
        missing = []
        account_ids = []
        with self.sessions() as db:
            supplier = None
            if invoice.supplier_id is None:
                missing.append("The invoice has no supplier.")
            else:
                supplier = db.get(Supplier, invoice.supplier_id)
                if supplier is None or supplier.tenant_id != tenant_id:
                    missing.append(f"Supplier {invoice.supplier_id} is not imported.")

            for number, item in enumerate(invoice.items, start=1):
                line = f'Line {number} "{item.name}"'
                option_id = next(
                    (f.option_id for f in item.custom_fields if f.custom_field_id == FIELD_ID), None
                )
                if option_id is None:
                    missing.append(f"{line} has no account.")
                    continue
                option = db.get(CustomFieldOption, option_id)
                if option is None or option.field_id != FIELD_ID or option.tenant_id != tenant_id:
                    missing.append(f"{line}: account option {option_id} is not imported.")
                    continue
                account_ids.append(option.xero_account_id)

        if missing:
            raise HTTPException(422, {"message": "Nothing was sent to Xero.", "missing": missing})
        return supplier.xero_contact_id, account_ids

    def get_bill(self, tenant_id, bill_id):
        return self.xero.read_from_xero(f"{self.url}/{bill_id}", tenant_id)["Invoices"][0]

    def find_sent_bill(self, tenant_id, sent):
        """Looks for the bill of a create request whose result we never learned.

        Returns its InvoiceID, or None if Xero does not have it.
        """
        ids, page = [], 1
        while True:
            bills = self.xero.read_from_xero(self.url, tenant_id, {
                "ContactIDs": sent["contact_id"],
                "Statuses": NOT_GONE,
                "where": 'Type=="ACCPAY"',
                "page": page,
                "pageSize": 100,
            })["Invoices"]
            ids += [b["InvoiceID"] for b in bills if b.get("InvoiceNumber") == sent["number"]]
            if len(bills) < 100:
                break
            page += 1

        if not ids:
            return None
        if sent["url"]:  # the link to Precoro shows which bill is ours
            ids = [i for i in ids if self.get_bill(tenant_id, i).get("Url") == sent["url"]]
            if not ids:
                return None
        if len(ids) != 1:
            raise HTTPException(409, (
                f"Xero already has a bill numbered {sent['number']} for this supplier, and the app "
                "can't tell whether it is this invoice. Nothing was sent. Check the bill in Xero."
            ))
        return ids[0]

    def push_invoice(self, db, attempt, invoice, replace_voided):
        """Creates or updates the bill. Returns Xero's copy of it."""
        tenant_id = attempt.tenant_id
        if tenant_id is None:
            raise HTTPException(409, "Not connected to Xero.")
        link = db.get(BillLink, (tenant_id, invoice.id))
        attempt.action = "update" if link else "create"
        contact_id, account_ids = self.find_links(invoice, tenant_id)  # check first
        bill = build_bill(invoice, contact_id, account_ids)
        earlier = earlier_attempts(db, attempt)

        # Did an earlier create work without us learning about it?
        found = None
        unknown = {json.dumps(a.sent, sort_keys=True) for a in earlier if a.maybe_created}
        for sent in unknown:
            found = self.find_sent_bill(tenant_id, json.loads(sent))
            if found:
                link = save_link(db, tenant_id, invoice.id, found)
                attempt.action = "update"
                db.commit()  # the bill exists, keep its ID whatever happens next
                break

        replaced = None
        if link and not found and self.get_bill(tenant_id, link.xero_invoice_id)["Status"] in GONE:
            if not replace_voided:
                raise HTTPException(409, (
                    "The bill was voided or deleted in Xero, so it can't be updated. "
                    "Nothing was sent. To create a new bill, send the invoice again "
                    "with replace_voided=true."
                ))
            replaced = link.xero_invoice_id
            attempt.action = "create"

        error_answers = sum(a.error_answers for a in earlier)
        for number in range(1, WRITE_TRIES + 1):
            creating = attempt.action == "create"
            if creating:
                bill.pop("InvoiceID", None)
                key = idempotency_key(
                    tenant_id, invoice.id, bill, replaced, error_answers + attempt.error_answers
                )
                attempt.maybe_created = True  # until Xero tells us
                attempt.sent = {
                    "contact_id": contact_id, "number": bill["InvoiceNumber"], "url": invoice.url,
                }
            else:
                bill["InvoiceID"] = link.xero_invoice_id  # Xero updates this bill
                key = uuid.uuid4().hex  # repeating an update does no harm
            db.commit()  # saved before the call, in case we never get to see the answer

            try:
                return self.xero.write_to_xero(self.url, tenant_id, bill, key, {"unitdp": 4})["Invoices"][0]
            except XeroError as error:
                if not error.maybe_done:
                    attempt.maybe_created = False
                if error.xero_status in (400, 500):
                    attempt.error_answers += 1
                if error.xero_status != 500 or number == WRITE_TRIES:
                    raise
            time.sleep(number)
            if creating:  # the 500 may have come after the bill was saved
                found = self.find_sent_bill(tenant_id, attempt.sent)
                if found:
                    link = save_link(db, tenant_id, invoice.id, found)
                    attempt.action = "update"

    def send_invoice(self, invoice, replace_voided):
        row = self.tokens.connection()
        tenant_id = row.tenant_id if row else None

        with invoice_lock(self.lock_engine, tenant_id, invoice.id) as db:
            # Saved as failed first, so no request to send is ever lost
            attempt = SendAttempt(
                tenant_id=tenant_id, invoice_id=invoice.id,
                outcome="failed", messages=[NO_RESULT],
            )
            db.add(attempt)
            db.commit()

            try:
                saved = self.push_invoice(db, attempt, invoice, replace_voided)
            except HTTPException as error:
                attempt.messages = error_list(error)
                db.commit()
                raise

            save_link(db, tenant_id, invoice.id, saved["InvoiceID"])
            for old in earlier_attempts(db, attempt):
                old.maybe_created = False  # we know the bill now
            attempt.maybe_created = False
            attempt.outcome = "integrated"
            attempt.messages = []
            db.commit()

        return {
            "action": "created" if attempt.action == "create" else "updated",
            "xero_invoice_id": saved["InvoiceID"],
            "total": check_total(Decimal(str(saved["Total"])), invoice.sum),
        }

    def invoice_status(self, invoice_id):
        row = self.tokens.connection()
        with self.sessions() as db:
            if row:
                tenant_id = row.tenant_id
            else:  # not connected: answer for the organisation it was last sent to
                tenant_id = db.scalar(
                    select(SendAttempt.tenant_id)
                    .where(SendAttempt.invoice_id == invoice_id, SendAttempt.tenant_id.is_not(None))
                    .order_by(SendAttempt.id.desc())
                    .limit(1)
                ) or db.scalar(
                    select(BillLink.tenant_id).where(BillLink.invoice_id == invoice_id).limit(1)
                )
            link = db.get(BillLink, (tenant_id, invoice_id)) if tenant_id else None
            attempts = db.scalars(
                select(SendAttempt)
                .where(
                    SendAttempt.invoice_id == invoice_id,
                    # without an organisation: sent while not connected
                    (SendAttempt.tenant_id == tenant_id) | SendAttempt.tenant_id.is_(None),
                )
                .order_by(SendAttempt.id.desc())
            ).all()

        if attempts:
            status = attempts[0].outcome
        else:  # a link alone: the bill was sent before attempts were recorded
            status = "integrated" if link else "not_integrated"
        return {
            "invoice_id": invoice_id,
            "status": status,
            "xero_invoice_id": link.xero_invoice_id if link else None,
            "attempts": [
                {"attempted_at": a.attempted_at, "action": a.action, "outcome": a.outcome,
                 "messages": a.messages}
                for a in attempts
            ],
        }


def get_invoice_service(
    request: Request, sessions: Sessions, tokens: Tokens, xero: Xero, settings: Config
):
    return InvoiceService(
        sessions, request.app.state.lock_engine, tokens, xero, settings.xero_api_url
    )


Invoices = Annotated[InvoiceService, Depends(get_invoice_service)]


@router.get("/invoices", response_class=HTMLResponse)
def invoices_page():
    return PAGE


@router.post("/invoices/send")
def send_invoice(invoice: Invoice, service: Invoices, replace_voided: bool = False):
    return service.send_invoice(invoice, replace_voided)


@router.get("/invoices/{invoice_id}/status")
def invoice_status(invoice_id: Annotated[int, Path(gt=0, lt=2**31)], service: Invoices):
    return service.invoice_status(invoice_id)
