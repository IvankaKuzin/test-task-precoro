"""Importing expense accounts as options of the Chart of accounts field (ID 12)."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import (ACCOUNT_IMPORT, connect, import_accounts, linked_in_postgres, options,
                      status)

NOT_CONNECTED = (401, 403, 409)


def by_account(client):
    rows = options(client)
    result = {r["account_id"]: r for r in rows}
    assert len(result) == len(rows), "one account has two options"
    assert len({r["id"] for r in rows}) == len(rows), "option IDs are not unique"
    return result


def test_imports_only_active_expense_accounts(connected, xero, database_url):
    rent = xero.add_account("469", "Rent", type_="OVERHEADS")
    goods = xero.add_account("310", "Cost of goods", type_="DIRECTCOSTS")
    xero.add_account("400", "Old advertising", status="ARCHIVED")
    for n, cls in enumerate(["ASSET", "EQUITY", "LIABILITY", "REVENUE"]):
        xero.add_account(f"9{n}", cls.title(), cls=cls)
    import_accounts(connected)
    found = by_account(connected)
    assert set(found) == {rent, goods}
    assert (found[rent]["code"], found[rent]["name"]) == ("469", "Rent")
    for account_id, option in found.items():
        assert str(option["id"]) != account_id
        assert linked_in_postgres(database_url, option["id"], account_id)


def test_account_without_a_code(connected, xero):
    account_id = xero.add_account(None, "Sundries")
    import_accounts(connected)
    option = by_account(connected)[account_id]
    assert option["name"] == "Sundries"
    assert not option["code"]


def test_same_name_is_two_accounts(connected, xero):
    ids = {xero.add_account("401", "Travel"), xero.add_account("402", "Travel")}
    import_accounts(connected)
    assert set(by_account(connected)) == ids


def test_importing_again_without_changes(connected, xero):
    xero.add_account("469", "Rent")
    import_accounts(connected)
    before = options(connected)
    import_accounts(connected)
    assert options(connected) == before


def test_importing_again_adds_new_and_renames_existing(connected, xero):
    rent = xero.add_account("469", "Rent")
    import_accounts(connected)
    own_id = by_account(connected)[rent]["id"]
    xero.accounts[rent]["Name"] = "Office rent"
    power = xero.add_account("445", "Power")
    import_accounts(connected)
    found = by_account(connected)
    assert set(found) == {rent, power}
    assert (found[rent]["id"], found[rent]["name"]) == (own_id, "Office rent")


def test_accounts_that_swap_names(connected, xero):
    first, second = xero.add_account("401", "A"), xero.add_account("402", "B")
    import_accounts(connected)
    xero.accounts[first]["Name"], xero.accounts[second]["Name"] = "B", "A"
    import_accounts(connected)
    found = by_account(connected)
    assert (found[first]["name"], found[second]["name"]) == ("B", "A")


def test_link_follows_the_account_id_not_the_code(connected, xero):
    account_id = xero.add_account("469", "Rent")
    import_accounts(connected)
    own_id = by_account(connected)[account_id]["id"]
    xero.accounts[account_id]["Code"] = "470"
    reused = xero.add_account("469", "Something else")
    import_accounts(connected)
    found = by_account(connected)
    assert set(found) == {account_id, reused}
    assert found[account_id]["id"] == own_id
    assert found[reused]["id"] != own_id


@pytest.mark.parametrize("change", ["archived", "reclassified", "deleted"])
def test_option_is_kept_when_the_account_stops_qualifying(connected, xero, change):
    account_id = xero.add_account("469", "Rent")
    import_accounts(connected)
    own_id = by_account(connected)[account_id]["id"]
    original = dict(xero.accounts[account_id])
    if change == "archived":
        xero.accounts[account_id]["Status"] = "ARCHIVED"
    elif change == "reclassified":
        xero.accounts[account_id]["Class"] = "ASSET"
    else:
        del xero.accounts[account_id]
    import_accounts(connected)
    assert by_account(connected)[account_id]["id"] == own_id   # Part 3 may point at it
    xero.accounts[account_id] = original
    import_accounts(connected)
    assert by_account(connected)[account_id]["id"] == own_id


def test_concurrent_imports_make_no_duplicates(connected, xero):
    ids = {xero.add_account(str(400 + n), f"Account {n}") for n in range(20)}
    xero.api_delay = 0.3
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(lambda _: import_accounts(connected), range(5)))
    assert set(by_account(connected)) == ids


def test_options_survive_restart_and_reconnect(make_client, xero):
    client = make_client()
    connect(client, xero)
    xero.add_account("469", "Rent")
    import_accounts(client)
    before = options(client)
    xero.revoke_everything()
    later = make_client()
    assert options(later) == before
    connect(later, xero)
    import_accounts(later)
    assert options(later) == before


def test_not_connected(client, xero):
    assert client.post(ACCOUNT_IMPORT).status_code in NOT_CONNECTED
    assert xero.api_requests == []
    assert options(client) == []


def test_revoked_in_xero(connected, xero):
    xero.revoke_everything()
    assert connected.post(ACCOUNT_IMPORT).status_code in NOT_CONNECTED
    assert status(connected)["connected"] is False


def test_expired_access_token_is_refreshed(client, xero):
    xero.expires_in = 0
    connect(client, xero)
    xero.expire_access_tokens()
    xero.expires_in = 1800
    account_id = xero.add_account("469", "Rent")
    import_accounts(client)
    assert set(by_account(client)) == {account_id}


@pytest.mark.parametrize("code", [429, 500, 503])
def test_xero_failure_changes_nothing(connected, xero, code):
    rent = xero.add_account("469", "Rent")
    import_accounts(connected)
    before = options(connected)
    xero.accounts[rent]["Name"] = "Office rent"
    xero.add_account("445", "Power")
    xero.fail["accounts"] = code
    assert connected.post(ACCOUNT_IMPORT).status_code in (429, 502, 503)
    assert options(connected) == before
    xero.fail.clear()
    import_accounts(connected)
    assert len(by_account(connected)) == 2
