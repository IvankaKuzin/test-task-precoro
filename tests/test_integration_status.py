"""Integration status of each invoice, and how sends cope with Xero's failures."""
import copy
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from conftest import (DISCONNECT, INVOICE_SEND, connect, import_accounts, import_suppliers,
                      options, status, suppliers)
from conftest import send_invoice as send_raw

# ---------------- ADAPT ----------------
INVOICE_STATUS = "/invoices/{}/status"       # GET
# The app's names on the left, the names these tests use on the right. An unknown value
# fails with a KeyError. An action is None when the send stopped before choosing one.
ACTIONS = {"create": "created", "update": "updated", None: None}
OUTCOMES = {"integrated": "succeeded", "failed": "failed"}


def invoice(supplier_id, option_id, invoice_id=9001):
    """Three lines, 1287.50 in total, in the shape of a Precoro document."""
    lines = [(501, "Office rent", "2", "500.00"),
             (502, "Cleaning", "5", "37.50"),
             (503, "Utilities", "1", "100.00")]
    return {
        "entity_type": "invoice",
        "id": invoice_id,
        "idn": f"INV-{invoice_id}",
        "issue_date": "2026-12-01",
        "due_date": "2026-12-31",
        "currency": "USD",
        "supplier_id": supplier_id,
        "sum": "1287.50",
        "items": [{"id": item_id, "name": name, "quantity": quantity, "price": price,
                   "custom_fields": [{"custom_field_id": 12, "option_id": option_id}]}
                  for item_id, name, quantity, price in lines],
    }


def send_invoice(client, document):
    return {"bill_id": send_raw(client, document)["xero_invoice_id"]}


def report(client, invoice_id=9001):
    response = client.get(INVOICE_STATUS.format(invoice_id))
    assert response.status_code == 200, response.text
    body = response.json()
    return {"status": body["status"], "bill_id": body["xero_invoice_id"],
            "attempts": [{"at": a["attempted_at"], "action": ACTIONS[a["action"]],
                          "outcome": OUTCOMES[a["outcome"]], "messages": a["messages"]}
                         for a in body["attempts"]]}
# ---------------------------------------


NOT_CONNECTED = (401, 403, 409)
REFUSED = (400, 422, 502)
XERO_DOWN = (429, 502, 503)


@pytest.fixture
def ready(connected, xero):
    """A connected app with a supplier and an account imported, and an invoice to send."""
    import_suppliers(connected, [xero.add_contact("Acme")])
    xero.add_account("469", "Rent")
    import_accounts(connected)
    document = invoice(suppliers(connected)[0]["id"], options(connected)[0]["id"])
    return SimpleNamespace(client=connected, document=document)


def send(ready):
    return ready.client.post(INVOICE_SEND, json=ready.document)


def history(body, field):
    return [attempt[field] for attempt in body["attempts"]]


def flaky(monkeypatch, xero, code, times):
    """Make the first `times` invoice calls answer `code`. Returns every invoice call made."""
    real, seen = xero._api, []

    def api(method, resource, query, headers, payload=None):
        if not resource.lower().startswith("invoices"):
            return real(method, resource, query, headers, payload)
        seen.append((time.monotonic(), method))
        if len(seen) <= times:
            return code, {"Title": "try later"}
        return real(method, resource, query, headers, payload)

    monkeypatch.setattr(xero, "_api", api)
    return seen


# ---- status and history ----
def test_invoice_never_sent_is_not_integrated(connected, xero):
    body = report(connected, 424242)
    assert body["status"] == "not_integrated"
    assert not body["bill_id"]
    assert body["attempts"] == []
    assert xero.api_requests == []


def test_successful_send(ready, xero):
    before = datetime.now(timezone.utc) - timedelta(seconds=5)
    result = send_invoice(ready.client, ready.document)
    after = datetime.now(timezone.utc) + timedelta(seconds=5)

    [(bill_id, bill)] = xero.bills.items()
    assert (bill["Type"], bill["Status"], len(bill["LineItems"])) == ("ACCPAY", "AUTHORISED", 3)
    assert str(bill["Total"]) == "1287.50"

    body = report(ready.client)
    assert body["status"] == "integrated"
    assert body["bill_id"] == result["bill_id"] == bill_id
    [attempt] = body["attempts"]
    assert (attempt["action"], attempt["outcome"]) == ("created", "succeeded")
    assert not attempt["messages"]
    assert before <= datetime.fromisoformat(attempt["at"]) <= after


def test_attempts_are_listed_newest_first(ready, xero):
    send_invoice(ready.client, ready.document)
    ready.document["items"][0]["quantity"] = "3"
    ready.document["sum"] = "1787.50"
    send_invoice(ready.client, ready.document)

    assert len(xero.bills) == 1
    body = report(ready.client)
    assert history(body, "action") == ["updated", "created"]
    assert history(body, "outcome") == ["succeeded", "succeeded"]
    times = [datetime.fromisoformat(at) for at in history(body, "at")]
    assert times == sorted(times, reverse=True)


def test_refusal_shows_xeros_messages_then_a_retry_succeeds(ready, xero):
    xero.currencies.clear()                 # Xero now refuses the invoice's currency
    message = "Organisation is not subscribed to this currency"

    response = send(ready)
    assert response.status_code in REFUSED
    assert message in response.text
    body = report(ready.client)
    assert body["status"] == "failed"
    assert not body["bill_id"]
    [attempt] = body["attempts"]
    assert (attempt["action"], attempt["outcome"]) == ("created", "failed")
    assert message in " ".join(attempt["messages"])

    xero.currencies.add("USD")
    result = send_invoice(ready.client, ready.document)
    body = report(ready.client)
    assert (body["status"], body["bill_id"]) == ("integrated", result["bill_id"])
    assert history(body, "outcome") == ["succeeded", "failed"]
    assert message in " ".join(body["attempts"][1]["messages"]), "old messages were lost"


def test_failed_update_keeps_the_bill_id(ready, xero):
    bill_id = send_invoice(ready.client, ready.document)["bill_id"]
    xero.currencies.clear()
    assert send(ready).status_code in REFUSED
    body = report(ready.client)
    assert (body["status"], body["bill_id"]) == ("failed", bill_id)
    assert history(body, "action") == ["updated", "created"]

    xero.currencies.add("USD")
    assert send_invoice(ready.client, ready.document)["bill_id"] == bill_id
    assert list(xero.bills) == [bill_id]
    assert report(ready.client)["status"] == "integrated"


@pytest.mark.parametrize("problem", ["supplier", "account"])
def test_send_refused_by_the_app_is_recorded(ready, xero, problem):
    if problem == "supplier":
        ready.document["supplier_id"] = 999999
    else:
        ready.document["items"][1]["custom_fields"][0]["option_id"] = 999999
    assert 400 <= send(ready).status_code < 500
    assert xero.writes == [], "nothing may be sent"
    body = report(ready.client)
    assert body["status"] == "failed"
    assert history(body, "outcome") == ["failed"]


@pytest.mark.parametrize("cut", ["disconnected", "revoked"])
def test_send_without_a_connection(ready, xero, cut):
    bill_id = send_invoice(ready.client, ready.document)["bill_id"]
    writes = len(xero.writes)
    if cut == "disconnected":
        assert ready.client.post(DISCONNECT).status_code < 400
        assert xero.connections == {}
    else:
        xero.revoke_everything()

    assert send(ready).status_code in NOT_CONNECTED
    assert status(ready.client)["connected"] is False
    assert len(xero.bills) == 1
    if cut == "disconnected":
        assert len(xero.writes) == writes
    body = report(ready.client)             # readable without a connection
    assert (body["status"], body["bill_id"]) == ("failed", bill_id)
    assert history(body, "outcome") == ["failed", "succeeded"]


def test_each_invoice_has_its_own_status(ready, xero):
    send_invoice(ready.client, ready.document)
    other = copy.deepcopy(ready.document)
    other.update(id=9002, idn="INV-9002")
    xero.currencies.clear()
    assert ready.client.post(INVOICE_SEND, json=other).status_code in REFUSED
    assert report(ready.client, 9001)["status"] == "integrated"
    assert len(report(ready.client, 9001)["attempts"]) == 1
    assert report(ready.client, 9002)["status"] == "failed"


def test_history_survives_restart(make_client, xero):
    client = make_client()
    connect(client, xero)
    import_suppliers(client, [xero.add_contact("Acme")])
    xero.add_account("469", "Rent")
    import_accounts(client)
    send_invoice(client, invoice(suppliers(client)[0]["id"], options(client)[0]["id"]))
    before = report(client)
    assert report(make_client()) == before


# ---- rate limits, errors, duplicates ----
def test_429_waits_as_told_and_finishes(ready, xero, monkeypatch):
    seen = flaky(monkeypatch, xero, 429, times=1)
    send_invoice(ready.client, ready.document)
    assert seen[1][0] - seen[0][0] >= 0.9, "Retry-After: 1 was ignored"
    assert len(xero.bills) == 1
    assert history(report(ready.client), "outcome") == ["succeeded"]   # one send, one attempt


@pytest.mark.parametrize("code", [500, 503])
def test_passing_server_error_is_retried(ready, xero, monkeypatch, code):
    flaky(monkeypatch, xero, code, times=1)
    send_invoice(ready.client, ready.document)
    assert len(xero.bills) == 1
    assert history(report(ready.client), "outcome") == ["succeeded"]


@pytest.mark.parametrize("code", [429, 500, 503])
def test_lasting_failure_is_recorded(ready, xero, code):
    xero.fail["invoices"] = code
    response = send(ready)
    assert response.status_code in XERO_DOWN
    body = report(ready.client)
    assert body["status"] == "failed"
    assert history(body, "outcome") == ["failed"]
    assert body["attempts"][0]["messages"]
    assert not any(secret in str(body) + response.text for secret in xero.issued)


def test_400_is_not_retried(ready, xero, monkeypatch):
    seen = flaky(monkeypatch, xero, 400, times=99)
    assert send(ready).status_code in REFUSED
    assert len([method for _, method in seen if method in ("POST", "PUT")]) <= 1
    assert len(seen) <= 2                   # at most a lookup and a write


def test_lost_response_does_not_create_a_second_bill(ready, xero):
    xero.lose_response = True               # Xero saves the bill, then answers 500
    send(ready)                             # may recover at once or report a failure
    result = send_invoice(ready.client, ready.document)
    assert list(xero.bills) == [result["bill_id"]]
    body = report(ready.client)
    assert (body["status"], body["bill_id"]) == ("integrated", result["bill_id"])
    assert len(body["attempts"]) == 2


def test_concurrent_sends_make_one_bill(ready, xero):
    xero.api_delay = 0.3
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: send_invoice(ready.client, ready.document), range(5)))
    assert len(xero.bills) == 1
    assert len({r["bill_id"] for r in results}) == 1
    assert sorted(history(report(ready.client), "action")) == ["created"] + ["updated"] * 4


def test_voided_bill_is_not_replaced(ready, xero):
    # Design choice: refuse and explain, rather than silently create a second bill.
    bill_id = send_invoice(ready.client, ready.document)["bill_id"]
    xero.bills[bill_id]["Status"] = "VOIDED"

    response = send(ready)
    assert response.status_code in (*REFUSED, 409)
    assert list(xero.bills) == [bill_id]
    body = report(ready.client)
    assert (body["status"], body["bill_id"]) == ("failed", bill_id)
    said = (response.text + " ".join(body["attempts"][0]["messages"])).lower()
    assert "void" in said or "not of valid status" in said
