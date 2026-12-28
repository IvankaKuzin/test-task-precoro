"""Sending an approved Precoro invoice to Xero as a bill."""
import copy
import logging
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from conftest import (INVOICE_SEND, connect, import_accounts, import_suppliers,
                      linked_in_postgres, options, start, status, suppliers)
from conftest import send_invoice as send_raw
from fake_xero import CLIENT_SECRET

NOT_CONNECTED = (401, 403, 409)
XERO_DOWN = (429, 502, 503)
REFUSED = (400, 409, 422)


def send_invoice(client, document):
    """Flattens the route's response into the names the tests use."""
    result = send_raw(client, document)
    return {"action": result["action"],
            "bill_id": result["xero_invoice_id"],
            "total": result["total"]["xero"],
            "difference": result["total"]["difference"]}


def item(item_id, name, description, quantity, price, net_sum, option_id):
    return {"id": item_id, "name": name, "description": description, "quantity": quantity,
            "price": price, "net_sum": net_sum,
            "custom_fields": [{"custom_field_id": 12, "option_id": option_id}]}


# The invoice from the task. supplier_id and option_id are replaced with the app's own IDs.
INVOICE = {
    "entity_type": "invoice", "id": 73015, "idn": "INV-2026-0042", "supplier_id": 1,
    "invoice_number": "PD-88213", "currency": "USD", "issue_date": "2026-12-01",
    "due_date": "2026-12-31", "url": "https://precoro.example/invoices/73015",
    "note": "Office refurbishment, December",
    "net_sum": "1287.50", "tax_sum": "0.00", "sum": "1287.50",
    "items": [
        item(501, "Ergonomic office chair", "Model K2, black", "5", "189.90", "949.50", 1),
        item(502, "Printer paper A4", "Box of 5 reams", "8", "32.25", "258.00", 2),
        item(503, "Delivery and assembly", None, "2.5", "32.00", "80.00", 1),
    ],
}


def set_option(line, option_id):
    line["custom_fields"] = [{"custom_field_id": 12, "option_id": option_id}]


def one_line(document, quantity, price, total):
    line = document["items"][0]
    line.update(quantity=quantity, price=price, net_sum=total)
    document.update(items=[line], net_sum=total, sum=total)


class World:
    """A connected app with one supplier and two expense accounts imported."""

    def __init__(self, client, xero, furniture_code="429"):
        self.contact = xero.add_contact("Acme")
        self.furniture = xero.add_account(furniture_code, "Furniture")
        self.paper = xero.add_account("461", "Stationery")
        import_suppliers(client, [self.contact])
        import_accounts(client)
        own = {o["account_id"]: o["id"] for o in options(client)}
        self.document = copy.deepcopy(INVOICE)
        self.document["supplier_id"] = suppliers(client)[0]["id"]
        for line, account in zip(self.document["items"],
                                 [self.furniture, self.paper, self.furniture]):
            set_option(line, own[account])


@pytest.fixture
def world(connected, xero):
    return World(connected, xero)


def only_bill(xero):
    assert len(xero.bills) == 1, f"expected one bill, found {len(xero.bills)}"
    return next(iter(xero.bills.values()))


def lines(bill):
    """Comparable view of the bill's lines. A name may share Description with the description."""
    return sorted((line["Description"], line["Quantity"], line["UnitAmount"], line["AccountID"])
                  for line in bill["LineItems"])


def assert_lines(bill, document, accounts):
    assert len(bill["LineItems"]) == len(document["items"])
    for source, account in zip(document["items"], accounts):
        [line] = [l for l in bill["LineItems"] if source["name"] in l["Description"]]
        if source["description"]:
            assert source["description"] in line["Description"]
        else:
            assert "None" not in line["Description"] and "null" not in line["Description"]
        assert line["Quantity"] == Decimal(source["quantity"])
        assert line["UnitAmount"] == Decimal(source["price"])
        assert line["AccountID"] == account


def test_authorisation_asks_for_the_invoice_scope(client):
    # Apps created from 2 March 2026 only get the granular scope.
    scopes = set(start(client)[1]["scope"].split())
    assert scopes & {"accounting.invoices", "accounting.transactions"}


# ---- turning it into a bill ----
def test_creates_an_approved_bill(connected, xero, world):
    result = send_invoice(connected, world.document)
    bill = only_bill(xero)
    assert result["action"] == "created"
    assert result["bill_id"] == bill["InvoiceID"]
    assert bill["Type"] == "ACCPAY"
    assert bill["Status"] == "AUTHORISED"
    assert bill["Contact"]["ContactID"] == world.contact
    assert bill["InvoiceNumber"] == "PD-88213"
    assert bill["CurrencyCode"] == "USD"
    assert (bill["Date"], bill["DueDate"]) == ("2026-12-01", "2026-12-31")
    assert bill["Url"] == INVOICE["url"]
    assert_lines(bill, world.document, [world.furniture, world.paper, world.furniture])


def test_bill_has_no_taxes(connected, xero, world):
    send_invoice(connected, world.document)
    bill = only_bill(xero)
    assert bill["TotalTax"] == 0
    assert bill["Total"] == Decimal("1287.50")


@pytest.mark.parametrize("number", ["absent", None, ""])
def test_idn_is_used_when_there_is_no_invoice_number(connected, xero, world, number):
    if number == "absent":
        del world.document["invoice_number"]
    else:
        world.document["invoice_number"] = number
    send_invoice(connected, world.document)
    assert only_bill(xero)["InvoiceNumber"] == "INV-2026-0042"


def test_other_currency(connected, xero, world):
    world.document["currency"] = "EUR"
    send_invoice(connected, world.document)
    assert only_bill(xero)["CurrencyCode"] == "EUR"


def test_four_decimal_places_are_kept(connected, xero, world):
    one_line(world.document, "1000", "0.0125", "12.50")    # needs unitdp=4
    result = send_invoice(connected, world.document)
    bill = only_bill(xero)
    assert bill["LineItems"][0]["UnitAmount"] == Decimal("0.0125")
    assert bill["Total"] == Decimal("12.50")
    assert Decimal(result["difference"]) == 0


def test_account_is_found_by_field_id_not_position(connected, xero, world):
    for line in world.document["items"]:
        line["custom_fields"].insert(0, {"custom_field_id": 7, "option_id": 999})
    send_invoice(connected, world.document)
    assert_lines(only_bill(xero), world.document,
                 [world.furniture, world.paper, world.furniture])


def test_account_without_a_code(connected, xero):
    world = World(connected, xero, furniture_code=None)
    send_invoice(connected, world.document)
    assert_lines(only_bill(xero), world.document,
                 [world.furniture, world.paper, world.furniture])


def test_account_code_changed_and_reused_since_import(connected, xero, world):
    xero.accounts[world.furniture]["Code"] = "430"
    xero.add_account("429", "Something else")
    send_invoice(connected, world.document)
    assert_lines(only_bill(xero), world.document,
                 [world.furniture, world.paper, world.furniture])


# ---- check first ----
def assert_refused(client, xero, document, expected):
    response = client.post(INVOICE_SEND, json=document)
    assert response.status_code in REFUSED, response.text
    messages = response.json()["detail"]["missing"]
    wanted = []
    for kind, *ids in expected:
        if kind == "supplier":
            wanted.append(f"Supplier {ids[0]} is not imported.")
            continue
        line_id, option_id = ids
        number, line = next((n, item) for n, item in enumerate(document["items"], 1)
                            if item["id"] == line_id)
        where = f'Line {number} "{line["name"]}"'
        wanted.append(f"{where} has no account." if option_id is None
                      else f"{where}: account option {option_id} is not imported.")
    assert sorted(messages) == sorted(wanted)
    assert xero.writes == [], "something was sent to Xero"


def test_supplier_not_imported(connected, xero, world):
    world.document["supplier_id"] = 999999
    assert_refused(connected, xero, world.document, {("supplier", 999999)})


def test_account_not_imported(connected, xero, world):
    set_option(world.document["items"][1], 999999)
    assert_refused(connected, xero, world.document, {("account", 502, 999999)})


@pytest.mark.parametrize("fields", [[], [{"custom_field_id": 7, "option_id": 1}]])
def test_line_without_an_account(connected, xero, world, fields):
    world.document["items"][2]["custom_fields"] = fields
    assert_refused(connected, xero, world.document, {("account", 503, None)})


def test_everything_missing_is_listed_at_once(connected, xero, world):
    world.document["supplier_id"] = 999999
    set_option(world.document["items"][0], 888888)
    set_option(world.document["items"][2], 888888)
    assert_refused(connected, xero, world.document,
                   {("supplier", 999999), ("account", 501, 888888), ("account", 503, 888888)})


def test_refused_update_leaves_the_bill_alone(connected, xero, world):
    send_invoice(connected, world.document)
    before = copy.deepcopy(xero.bills)
    xero.writes.clear()
    set_option(world.document["items"][1], 999999)
    assert_refused(connected, xero, world.document, {("account", 502, 999999)})
    assert xero.bills == before


# ---- link and send again ----
def test_bill_is_linked_to_the_invoice(connected, xero, world, database_url):
    bill_id = send_invoice(connected, world.document)["bill_id"]
    assert linked_in_postgres(database_url, INVOICE["id"], bill_id)


def test_sending_unchanged_again_keeps_one_bill(connected, xero, world):
    first = send_invoice(connected, world.document)
    before = lines(only_bill(xero))
    second = send_invoice(connected, world.document)
    assert second["action"] == "updated"
    assert second["bill_id"] == first["bill_id"]
    assert lines(only_bill(xero)) == before


def test_changes_in_precoro_update_the_bill(connected, xero, world):
    bill_id = send_invoice(connected, world.document)["bill_id"]
    changed = world.document
    changed.update(invoice_number="PD-88213-A", due_date="2027-01-15",
                   net_sum="1369.90", sum="1369.90")
    chair, paper, _ = changed["items"]
    chair.update(quantity="6", net_sum="1139.40")               # changed
    lamp = copy.deepcopy(paper)                                 # added; delivery removed
    lamp.update(id=504, name="Desk lamp", description="LED", quantity="1",
                price="230.50", net_sum="230.50")
    changed["items"] = [chair, lamp]
    assert send_invoice(connected, changed)["bill_id"] == bill_id
    bill = only_bill(xero)
    assert (bill["InvoiceNumber"], bill["DueDate"]) == ("PD-88213-A", "2027-01-15")
    assert bill["Status"] == "AUTHORISED"
    assert bill["Total"] == Decimal("1369.90")
    assert_lines(bill, changed, [world.furniture, world.paper])


def test_changing_back_is_applied(connected, xero, world):
    # Catches an Idempotency-Key built only from the content: Xero would replay the old answer.
    original = copy.deepcopy(world.document)
    send_invoice(connected, original)
    changed = copy.deepcopy(original)
    changed["due_date"] = "2027-01-15"
    send_invoice(connected, changed)
    send_invoice(connected, original)
    assert only_bill(xero)["DueDate"] == "2026-12-31"


def test_two_invoices_with_one_supplier_number_are_two_bills(connected, xero, world):
    first = send_invoice(connected, world.document)
    other = copy.deepcopy(world.document)
    other.update(id=73016, idn="INV-2026-0043")
    second = send_invoice(connected, other)
    assert second["action"] == "created"
    assert second["bill_id"] != first["bill_id"]
    assert len(xero.bills) == 2


def test_link_survives_restart_and_reconnect(make_client, xero):
    client = make_client()
    connect(client, xero)
    world = World(client, xero)
    bill_id = send_invoice(client, world.document)["bill_id"]
    xero.connections.clear()
    later = make_client()
    connect(later, xero)
    assert send_invoice(later, world.document)["bill_id"] == bill_id
    only_bill(xero)


def test_concurrent_sends_make_one_bill(connected, xero, world):
    xero.api_delay = 0.3
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: send_invoice(connected, world.document), range(5)))
    only_bill(xero)
    assert sorted(r["action"] for r in results) == ["created"] + ["updated"] * 4


def test_retry_after_a_lost_response_makes_one_bill(connected, xero, world):
    xero.lose_response = True          # Xero creates the bill, the app never hears of it
    response = connected.post(INVOICE_SEND, json=world.document)
    assert response.status_code in (200, *XERO_DOWN)       # 200 if the app retried itself
    send_invoice(connected, world.document)
    only_bill(xero)


def test_paid_bill_is_not_replaced(connected, xero, world):
    bill_id = send_invoice(connected, world.document)["bill_id"]
    xero.bills[bill_id]["Status"] = "PAID"
    response = connected.post(INVOICE_SEND, json=world.document)
    assert response.status_code in (*REFUSED, 502)
    assert only_bill(xero)["InvoiceID"] == bill_id


# ---- check the result ----
@pytest.mark.parametrize("precoro_sum,difference", [
    ("1287.50", "0"), ("1287.51", "-0.01"), ("1200.00", "87.50")])
def test_reports_the_difference_from_precoros_sum(connected, xero, world,
                                                  precoro_sum, difference):
    world.document["sum"] = precoro_sum
    result = send_invoice(connected, world.document)
    assert Decimal(result["total"]) == Decimal("1287.50")
    assert Decimal(result["difference"]) == Decimal(difference)
    only_bill(xero)                    # a difference is reported, the bill is still there


@pytest.mark.parametrize("again", [False, True], ids=["create", "update"])
def test_compares_the_total_that_xero_returned(connected, xero, world, again):
    if again:
        send_invoice(connected, world.document)
    xero.total_adjustment = Decimal("0.01")
    result = send_invoice(connected, world.document)
    assert Decimal(result["total"]) == Decimal("1287.51")
    assert Decimal(result["difference"]) == Decimal("0.01")


# ---- connection and Xero problems ----
def test_not_connected(client, xero):
    assert client.post(INVOICE_SEND, json=INVOICE).status_code in (*NOT_CONNECTED, 422)
    assert xero.api_requests == []


def test_revoked_in_xero(connected, xero, world):
    xero.revoke_everything()
    response = connected.post(INVOICE_SEND, json=world.document)
    assert response.status_code in NOT_CONNECTED
    assert status(connected)["connected"] is False
    assert xero.bills == {}


def test_token_rejected_before_expiry_is_refreshed(connected, xero, world):
    xero.expire_access_tokens()
    send_invoice(connected, world.document)
    only_bill(xero)
    assert len(xero.calls("POST", "/connect/token", "refresh_token")) == 1


@pytest.mark.parametrize("code", [429, 500, 503])
@pytest.mark.parametrize("again", [False, True], ids=["create", "update"])
def test_xero_failure_changes_nothing(connected, xero, world, code, again):
    if again:
        send_invoice(connected, world.document)
    before = copy.deepcopy(xero.bills)
    xero.fail["invoices"] = code
    assert connected.post(INVOICE_SEND, json=world.document).status_code in XERO_DOWN
    assert xero.bills == before
    xero.fail.clear()
    result = send_invoice(connected, world.document)
    assert result["action"] == ("updated" if again else "created")
    only_bill(xero)


@pytest.mark.parametrize("problem", ["archived account", "currency not enabled"])
def test_bill_xero_rejects_is_reported_and_can_be_resent(connected, xero, world, problem):
    if problem == "archived account":
        xero.accounts[world.paper]["Status"] = "ARCHIVED"
    else:
        xero.currencies.remove("USD")
    response = connected.post(INVOICE_SEND, json=world.document)
    assert response.status_code in (*REFUSED, 502), response.text
    assert xero.bills == {}
    xero.accounts[world.paper]["Status"] = "ACTIVE"
    xero.currencies.add("USD")
    assert send_invoice(connected, world.document)["action"] == "created"


def test_no_secrets_in_logs_or_responses(connected, xero, world, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    responses = [connected.post(INVOICE_SEND, json=world.document)]
    xero.fail["invoices"] = 500
    responses.append(connected.post(INVOICE_SEND, json=world.document))
    out, err = capfd.readouterr()
    logged = "\n".join([out, err, *(f"{r.getMessage()} {r.exc_text or ''}"
                                    for r in caplog.records)])
    returned = "\n".join(f"{r.headers} {r.text}" for r in responses)
    for secret in [CLIENT_SECRET, *xero.issued]:
        assert not (secret in logged), "a secret reached the logs"
        assert not (secret in returned), "a secret reached the browser"


def test_show_response(connected, xero, world):
    ok = connected.post(INVOICE_SEND, json=world.document)
    print("\nSUCCESS", ok.status_code, ok.json())

    world.document["supplier_id"] = 999999
    bad = connected.post(INVOICE_SEND, json=world.document)
    print("REFUSED", bad.status_code, bad.json())


def test_id_too_big_for_the_database_is_refused(connected, xero, world):
    world.document["id"] = 2**31
    response = connected.post(INVOICE_SEND, json=world.document)
    assert response.status_code == 422, response.text
    assert xero.writes == []
