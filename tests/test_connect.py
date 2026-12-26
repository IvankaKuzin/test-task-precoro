from urllib.parse import urlsplit

import pytest

from conftest import CALLBACK, REDIRECT_URI, connect, start, status
from fake_xero import CLIENT_ID, CLIENT_SECRET, ORG_NAME

TOKEN = "/connect/token"


def test_starts_disconnected(client):
    body = status(client)
    assert body["connected"] is False
    assert not body.get("organisation")


def test_connect_redirects_to_xero_with_correct_parameters(client, xero):
    url, query = start(client)
    assert url.netloc == urlsplit(xero.url).netloc
    assert url.path == "/identity/connect/authorize"
    assert query["response_type"] == "code"
    assert query["client_id"] == CLIENT_ID
    assert query["redirect_uri"] == REDIRECT_URI
    assert "offline_access" in query["scope"].split()
    assert len(query["state"]) >= 16
    assert CLIENT_SECRET not in url.geturl()


def test_state_is_different_every_time(client):
    assert start(client)[1]["state"] != start(client)[1]["state"]


def test_callback_connects_and_shows_organisation(client, xero):
    connect(client, xero)
    body = status(client)
    assert body["connected"] is True
    assert body["organisation"] == ORG_NAME
    assert len(xero.calls("POST", TOKEN, "authorization_code")) == 1


@pytest.mark.parametrize("state", ["forged-state-value", "", None])
def test_callback_rejects_bad_state(client, xero, state):
    _, query = start(client)
    params = {"code": xero.new_code(query["redirect_uri"])}
    if state is not None:
        params["state"] = state
    response = client.get(CALLBACK, params=params)
    assert response.status_code in (400, 403, 422)
    assert xero.calls("POST", TOKEN) == []
    assert status(client)["connected"] is False


def test_state_from_another_browser_is_rejected(make_client, xero):
    victim = make_client()
    _, query = start(victim)
    victim.cookies.clear()                    # same server, different browser
    response = victim.get(CALLBACK, params={
        "code": xero.new_code(query["redirect_uri"]), "state": query["state"]})
    assert response.status_code in (400, 403)
    assert xero.calls("POST", TOKEN) == []


def test_state_cannot_be_replayed(client, xero):
    _, state = connect(client, xero)
    response = client.get(CALLBACK, params={
        "code": xero.new_code(REDIRECT_URI), "state": state})
    assert response.status_code in (400, 403)
    assert len(xero.calls("POST", TOKEN)) == 1


def test_user_declines_consent(client, xero):
    _, query = start(client)
    response = client.get(CALLBACK, params={"error": "access_denied", "state": query["state"]})
    assert response.status_code < 500
    assert xero.calls("POST", TOKEN) == []
    assert status(client)["connected"] is False


@pytest.mark.parametrize("failure", [400, 500])
def test_failed_code_exchange_leaves_app_disconnected(client, xero, failure):
    _, query = start(client)
    xero.fail["token"] = failure
    response = client.get(CALLBACK, params={
        "code": xero.new_code(query["redirect_uri"]), "state": query["state"]})
    assert response.status_code in (200, 302, 303, 400, 502, 503)
    xero.fail.clear()
    assert status(client)["connected"] is False


def test_connection_survives_restart(make_client, xero):
    connect(make_client(), xero)
    body = status(make_client())
    assert body["connected"] is True
    assert body["organisation"] == ORG_NAME
