"""Refreshing, and what happens when Xero stops accepting the tokens."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import STATUS, connect, status
from fake_xero import ORG_NAME

TOKEN = "/connect/token"


def refreshes(xero):
    return xero.calls("POST", TOKEN, "refresh_token")


def test_valid_token_is_not_refreshed(client, xero):
    connect(client, xero)
    for _ in range(3):
        assert status(client)["connected"] is True
    assert refreshes(xero) == []


def test_expired_token_is_refreshed_without_the_user(client, xero):
    xero.expires_in = 0
    connect(client, xero)
    xero.expire_access_tokens()
    xero.expires_in = 1800
    body = status(client)
    assert body == {**body, "connected": True, "organisation": ORG_NAME}
    assert len(refreshes(xero)) == 1
    assert len(xero.calls("POST", TOKEN, "authorization_code")) == 1


def test_rotated_refresh_token_is_stored(make_client, xero):
    xero.expires_in = 0                       # every token is immediately stale
    first = make_client()
    connect(first, xero)
    assert status(first)["connected"] is True
    second = make_client()                    # must read the newest token from Postgres
    assert status(second)["connected"] is True
    used = [form["refresh_token"] for _, _, form in refreshes(xero)]
    assert len(used) >= 2
    assert len(used) == len(set(used))


def test_401_before_expiry_triggers_refresh(client, xero):
    connect(client, xero)
    xero.expire_access_tokens()               # Xero rejects it although it looks fresh
    assert status(client)["connected"] is True
    assert len(refreshes(xero)) == 1


def test_concurrent_requests_refresh_only_once(client, xero):
    xero.expires_in = 0
    connect(client, xero)
    xero.expires_in = 1800
    xero.refresh_delay = 0.3
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: status(client), range(5)))
    assert all(r["connected"] for r in results), results
    assert len(refreshes(xero)) == 1
    assert status(client)["connected"] is True


def test_revoked_in_xero_shows_disconnected(make_client, xero):
    client = make_client()
    connect(client, xero)
    xero.revoke_everything()
    body = status(client)
    assert body["connected"] is False
    assert not body.get("organisation")
    assert status(make_client())["connected"] is False    # and it is remembered


def test_dead_tokens_are_not_retried_forever(client, xero):
    connect(client, xero)
    xero.revoke_everything()
    status(client)
    count = len(xero.requests)
    status(client)
    assert len(xero.requests) == count


def test_organisation_removed_but_tokens_still_valid(client, xero):
    connect(client, xero)
    xero.connections.clear()
    assert status(client)["connected"] is False


def test_can_reconnect_after_revocation(client, xero):
    connect(client, xero)
    xero.revoke_everything()
    assert status(client)["connected"] is False
    connect(client, xero)
    assert status(client)["connected"] is True


@pytest.mark.parametrize("endpoint,code", [
    ("token", 500), ("token", 503), ("token", 429), ("connections", 503)])
def test_temporary_xero_failure_does_not_discard_the_connection(client, xero, endpoint, code):
    xero.expires_in = 0
    connect(client, xero)
    xero.expires_in = 1800
    xero.fail[endpoint] = code
    response = client.get(STATUS)
    assert response.status_code in (200, 502, 503)        # handled, not a crash
    xero.fail.clear()
    assert status(client)["connected"] is True            # no new consent needed
    assert len(xero.calls("POST", TOKEN, "authorization_code")) == 1
