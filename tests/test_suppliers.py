"""Listing Xero contacts, importing them as suppliers, and refreshing the copies."""
import logging
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import (CONTACTS, SUPPLIER_IMPORT, SUPPLIER_REFRESH, connect, contacts_page,
                      import_suppliers, linked_in_postgres, refresh_suppliers, start, status,
                      suppliers)
from fake_xero import CLIENT_SECRET, TENANT_ID, guid

NOT_CONNECTED = (401, 403, 409)
XERO_DOWN = (429, 502, 503)


def all_contacts(client):
    found, page, has_more = [], 1, True
    while has_more:
        rows, has_more = contacts_page(client, page)
        found += rows
        page += 1
        assert page < 50, "has_more never became false"
    return found


def by_contact(client):
    rows = suppliers(client)
    result = {r["contact_id"]: r for r in rows}
    assert len(result) == len(rows), "one contact was imported twice"
    return result


def statuses(results):
    return {r["contact_id"]: r["status"] for r in results}


def acme(xero, **changes):
    fields = {"EmailAddress": "ap@acme.example", "TaxNumber": "UA123456789",
              "DefaultCurrency": "EUR", **changes}
    return xero.add_contact("Acme", **fields)


def test_authorisation_asks_for_the_scopes_needed(client):
    scopes = set(start(client)[1]["scope"].split())
    assert scopes & {"accounting.contacts", "accounting.contacts.read"}
    assert scopes & {"accounting.settings", "accounting.settings.read"}


# ---- list ----
def test_lists_active_contacts_including_ones_not_yet_suppliers_in_xero(connected, xero):
    # Xero sets IsSupplier only once a contact has a bill, so it must not be a filter.
    new = xero.add_contact("New vendor", IsSupplier=False)
    used = xero.add_contact("Used vendor", IsSupplier=True)
    xero.add_contact("Old vendor", ContactStatus="ARCHIVED")
    xero.add_contact("Erased", ContactStatus="GDPRREQUEST")
    rows = all_contacts(connected)
    assert {r["contact_id"] for r in rows} == {new, used}
    assert not any(r["imported"] for r in rows)


def test_list_is_paged(connected, xero):
    ids = {xero.add_contact(f"Vendor {n:03}") for n in range(250)}
    rows, has_more = contacts_page(connected)
    assert has_more is True
    assert 0 < len(rows) <= 100
    assert len(xero.api_requests) == 1, "one page for the user should cost one Xero call"
    seen = [r["contact_id"] for r in all_contacts(connected)]
    assert len(seen) == len(set(seen)) == 250
    assert set(seen) == ids


def test_list_marks_imported_contacts(connected, xero):
    first, second = acme(xero), xero.add_contact("Bolt")
    import_suppliers(connected, [first])
    marks = {r["contact_id"]: r["imported"] for r in all_contacts(connected)}
    assert marks == {first: True, second: False}


# ---- import ----
def test_import_copies_fields_and_links_the_contact(connected, xero, database_url):
    contact_id = acme(xero)
    xero.add_contact("Not picked")
    assert statuses(import_suppliers(connected, [contact_id])) == {contact_id: "imported"}
    [supplier] = suppliers(connected)
    assert supplier == {**supplier, "contact_id": contact_id, "name": "Acme",
                        "email": "ap@acme.example", "tax_number": "UA123456789",
                        "currency": "EUR"}
    assert str(supplier["id"]) != contact_id
    assert linked_in_postgres(database_url, supplier["id"], contact_id)
    assert {query_resource for query_resource, _ in xero.api_requests} == {"Contacts"}


def test_import_contact_with_only_a_name(connected, xero):
    contact_id = xero.add_contact("Bare")
    import_suppliers(connected, [contact_id])
    [supplier] = suppliers(connected)
    for field in ("email", "tax_number", "currency"):
        assert not supplier[field]


def test_non_ascii_values_survive(connected, xero):
    contact_id = xero.add_contact('ТОВ "Їжак & Ґава"')
    import_suppliers(connected, [contact_id])
    assert suppliers(connected)[0]["name"] == 'ТОВ "Їжак & Ґава"'


def test_two_contacts_with_the_same_details_are_two_suppliers(connected, xero):
    ids = [acme(xero), acme(xero)]
    import_suppliers(connected, ids)
    assert set(by_contact(connected)) == set(ids)


def test_contact_from_a_later_page_can_be_imported(connected, xero):
    ids = [xero.add_contact(f"Vendor {n:03}") for n in range(230)]
    import_suppliers(connected, [ids[-1]])
    assert set(by_contact(connected)) == {ids[-1]}


def test_importing_again_reports_already_imported(connected, xero):
    first, second = acme(xero), xero.add_contact("Bolt")
    import_suppliers(connected, [first])
    own_id = by_contact(connected)[first]["id"]
    results = import_suppliers(connected, [first, second])
    assert statuses(results) == {first: "already_imported", second: "imported"}
    assert set(by_contact(connected)) == {first, second}
    assert by_contact(connected)[first]["id"] == own_id


def test_same_contact_twice_in_one_request(connected, xero):
    contact_id = acme(xero)
    results = import_suppliers(connected, [contact_id, contact_id])
    assert "imported" in [r["status"] for r in results]
    assert list(by_contact(connected)) == [contact_id]


def test_concurrent_imports_make_one_supplier(connected, xero):
    contact_id = acme(xero)
    xero.api_delay = 0.3
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(
            lambda _: statuses(import_suppliers(connected, [contact_id])), range(5)))
    assert sorted(r[contact_id] for r in results) == ["already_imported"] * 4 + ["imported"]
    assert list(by_contact(connected)) == [contact_id]


def test_unknown_and_archived_contacts_are_reported_and_the_rest_imported(connected, xero):
    good = acme(xero)
    archived = xero.add_contact("Old", ContactStatus="ARCHIVED")
    unknown = guid("no-such-contact")
    result = statuses(import_suppliers(connected, [archived, good, unknown]))
    assert result[good] == "imported"
    for bad in (archived, unknown):
        assert result[bad] not in ("imported", "already_imported")
    assert list(by_contact(connected)) == [good]


# ---- update ----
def test_refresh_updates_every_copied_field(connected, xero):
    contact_id = acme(xero)
    import_suppliers(connected, [contact_id])
    own_id = suppliers(connected)[0]["id"]
    xero.contacts[contact_id].update(Name="Acme GmbH", EmailAddress="new@acme.example",
                                     TaxNumber="DE999", DefaultCurrency="USD")
    refresh_suppliers(connected)
    [supplier] = suppliers(connected)
    assert supplier == {**supplier, "id": own_id, "contact_id": contact_id,
                        "name": "Acme GmbH", "email": "new@acme.example",
                        "tax_number": "DE999", "currency": "USD"}


def test_refresh_clears_values_removed_in_xero(connected, xero):
    contact_id = acme(xero)
    import_suppliers(connected, [contact_id])
    for field in ("EmailAddress", "TaxNumber", "DefaultCurrency"):
        del xero.contacts[contact_id][field]
    refresh_suppliers(connected)
    for field in ("email", "tax_number", "currency"):
        assert not suppliers(connected)[0][field]


def test_refresh_does_not_import_other_contacts(connected, xero):
    contact_id = acme(xero)
    import_suppliers(connected, [contact_id])
    xero.add_contact("Never picked")
    refresh_suppliers(connected)
    assert list(by_contact(connected)) == [contact_id]


@pytest.mark.parametrize("gone", ["archived", "deleted"])
def test_refresh_keeps_suppliers_whose_contact_is_gone(connected, xero, gone):
    lost, kept = acme(xero), xero.add_contact("Bolt")
    import_suppliers(connected, [lost, kept])
    own_id = by_contact(connected)[lost]["id"]
    if gone == "archived":
        xero.contacts[lost]["ContactStatus"] = "ARCHIVED"
    else:
        del xero.contacts[lost]
    xero.contacts[kept]["Name"] = "Bolt Ltd"
    refresh_suppliers(connected)
    assert by_contact(connected)[lost]["id"] == own_id
    assert by_contact(connected)[kept]["name"] == "Bolt Ltd"


def test_refresh_covers_more_suppliers_than_one_xero_page(connected, xero):
    ids = [xero.add_contact(f"Vendor {n:03}") for n in range(150)]
    import_suppliers(connected, ids)
    for contact_id in ids:
        xero.contacts[contact_id]["Name"] += " renamed"
    refresh_suppliers(connected)
    rows = suppliers(connected)
    assert len(rows) == 150
    assert all(r["name"].endswith(" renamed") for r in rows)


# ---- connection problems ----
def test_suppliers_and_links_survive_restart_and_reconnect(make_client, xero):
    client = make_client()
    connect(client, xero)
    contact_id = acme(xero)
    import_suppliers(client, [contact_id])
    before = suppliers(client)
    xero.revoke_everything()
    later = make_client()
    assert suppliers(later) == before
    connect(later, xero)
    assert statuses(import_suppliers(later, [contact_id])) == {contact_id: "already_imported"}
    assert suppliers(later) == before


def calls(client, contact_id):
    return {"list": lambda: client.get(CONTACTS, params={"page": 1}),
            "import": lambda: client.post(SUPPLIER_IMPORT, json={"contact_ids": [contact_id]}),
            "refresh": lambda: client.post(SUPPLIER_REFRESH)}


@pytest.mark.parametrize("action", ["list", "import"])
def test_not_connected(client, xero, action):
    assert calls(client, acme(xero))[action]().status_code in NOT_CONNECTED
    assert xero.api_requests == []


@pytest.mark.parametrize("action", ["list", "import", "refresh"])
def test_revoked_in_xero(connected, xero, action):
    contact_id = acme(xero)
    import_suppliers(connected, [contact_id])
    before = suppliers(connected)
    xero.revoke_everything()
    assert calls(connected, contact_id)[action]().status_code in NOT_CONNECTED
    assert status(connected)["connected"] is False
    assert suppliers(connected) == before


def test_expired_access_token_is_refreshed(client, xero):
    xero.expires_in = 0
    connect(client, xero)
    xero.expire_access_tokens()
    xero.expires_in = 1800
    contact_id = acme(xero)
    assert statuses(import_suppliers(client, [contact_id])) == {contact_id: "imported"}


def test_token_rejected_before_expiry_is_refreshed(connected, xero):
    contact_id = acme(xero)
    xero.expire_access_tokens()
    assert statuses(import_suppliers(connected, [contact_id])) == {contact_id: "imported"}
    assert len(xero.calls("POST", "/connect/token", "refresh_token")) == 1


@pytest.mark.parametrize("code", [429, 500, 503])
@pytest.mark.parametrize("action", ["list", "import", "refresh"])
def test_xero_failure_changes_nothing(connected, xero, action, code):
    contact_id = acme(xero)
    other = xero.add_contact("Bolt")
    import_suppliers(connected, [contact_id])
    before = suppliers(connected)
    xero.contacts[contact_id]["Name"] = "Renamed"
    xero.fail["contacts"] = code
    assert calls(connected, other)[action]().status_code in XERO_DOWN
    assert suppliers(connected) == before
    xero.fail.clear()
    assert status(connected)["connected"] is True
    assert calls(connected, other)[action]().status_code == 200


def test_requests_name_the_connected_organisation(connected, xero):
    # The fake answers 403 without the right xero-tenant-id header.
    acme(xero)
    assert contacts_page(connected)[0], f"expected contacts of {TENANT_ID}"


def test_no_secrets_in_logs_or_responses(connected, xero, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    actions = calls(connected, acme(xero))
    responses = [action() for action in actions.values()]
    xero.fail["contacts"] = 500
    responses += [action() for action in actions.values()]
    out, err = capfd.readouterr()
    logged = "\n".join([out, err, *(f"{r.getMessage()} {r.exc_text or ''}"
                                    for r in caplog.records)])
    returned = "\n".join(f"{r.headers} {r.text}" for r in responses)
    for secret in [CLIENT_SECRET, *xero.issued]:
        assert not (secret in logged), "a secret reached the logs"
        assert not (secret in returned), "a secret reached the browser"
