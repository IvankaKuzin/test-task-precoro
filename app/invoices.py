"""Sending Precoro invoices to Xero as bills."""

import hashlib
import json
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select

from app.accounts import FIELD_ID
from app.config import get_settings
from app.db import BillLink, CustomFieldOption, Session, Supplier
from app.xero import get_tenant_id, write_to_xero

INVOICES_URL = get_settings().xero_api_url + "/Invoices"

router = APIRouter()

# the text is sent exactly as pasted, so amounts stay exact
PAGE = """
<!doctype html>
<meta charset="utf-8">
<title>Invoices</title>
<p><a href="/">Home</a></p>
<h1>Send an invoice to Xero</h1>
<p><label for="invoice">Precoro invoice (JSON)</label></p>
<textarea id="invoice" rows="25" cols="90" spellcheck="false"></textarea>
<p><button id="send">Send to Xero</button></p>
<pre id="result" style="white-space: pre-wrap"></pre>
<script>
  const button = document.getElementById("send");
  const result = document.getElementById("result");

  button.onclick = async () => {
    button.disabled = true;  // no double sends
    result.textContent = "Sending...";
    try {
      const response = await fetch("/invoices/send", {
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


class CustomFieldValue(BaseModel):
    custom_field_id: int
    option_id: int | None = None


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
    id: int
    idn: str
    supplier_id: int | None = None
    invoice_number: str | None = None
    currency: str
    issue_date: date
    due_date: date
    url: str | None = None
    sum: Amount
    items: list[Item] = Field(min_length=1)


def find_links(invoice, tenant_id):
    """Returns the ContactID and one AccountID per item.

    Raises 422 with everything that is missing.
    """
    missing = []
    account_ids = []
    with Session() as db:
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


def idempotency_key(tenant_id, invoice_id, bill):
    """The same new bill always gets the same key, so a retry can't create it twice."""
    text = json.dumps([tenant_id, invoice_id, bill], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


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


@router.get("/invoices", response_class=HTMLResponse)
def invoices_page():
    return PAGE


@router.post("/invoices/send")
def send_invoice(invoice: Invoice):
    tenant_id = get_tenant_id()
    contact_id, account_ids = find_links(invoice, tenant_id)  # check first
    bill = build_bill(invoice, contact_id, account_ids)

    with Session.begin() as db:
        # one send of this invoice at a time, the lock is released at the end of the block
        lock = func.hashtextextended(f"{tenant_id}:{invoice.id}", 0)
        db.execute(select(func.pg_advisory_xact_lock(lock)))

        link = db.get(BillLink, (tenant_id, invoice.id))
        key = None
        if link:
            bill["InvoiceID"] = link.xero_invoice_id  # Xero updates this bill
        else:
            key = idempotency_key(tenant_id, invoice.id, bill)

        data = write_to_xero(INVOICES_URL, tenant_id, bill, {"unitdp": 4}, key)
        saved = data["Invoices"][0]

        if link is None:
            db.add(BillLink(
                tenant_id=tenant_id, invoice_id=invoice.id, xero_invoice_id=saved["InvoiceID"],
            ))

    return {
        "action": "updated" if link else "created",
        "xero_invoice_id": saved["InvoiceID"],
        "total": check_total(Decimal(str(saved["Total"])), invoice.sum),
    }
