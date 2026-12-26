from conftest import DISCONNECT, connect, status

OK = (200, 204, 302, 303)


def test_disconnect_removes_connection_on_both_sides(make_client, xero):
    client = make_client()
    connect(client, xero)
    assert client.post(DISCONNECT).status_code in OK
    assert xero.connections == {}             # DELETE /connections/{id} or revocation
    assert status(client)["connected"] is False
    assert status(make_client())["connected"] is False


def test_disconnect_with_expired_access_token(client, xero):
    xero.expires_in = 0
    connect(client, xero)
    xero.expire_access_tokens()
    xero.expires_in = 1800
    assert client.post(DISCONNECT).status_code in OK
    assert xero.connections == {}


def test_disconnect_when_already_revoked_in_xero(client, xero):
    connect(client, xero)
    xero.revoke_everything()
    assert client.post(DISCONNECT).status_code in OK
    assert status(client)["connected"] is False


def test_disconnect_when_not_connected_is_harmless(client, xero):
    assert client.post(DISCONNECT).status_code in (*OK, 404, 409)
    assert status(client)["connected"] is False


def test_failed_disconnect_is_not_reported_as_success(client, xero):
    connect(client, xero)
    xero.fail = {"connections": 503, "revoke": 503, "token": 503}
    assert client.post(DISCONNECT).status_code in (502, 503)
    xero.fail = {}
    assert status(client)["connected"] is True             # tokens kept, user can retry
    assert client.post(DISCONNECT).status_code in OK
    assert xero.connections == {}


def test_get_cannot_disconnect(client, xero):
    connect(client, xero)
    assert client.get(DISCONNECT).status_code == 405
    assert xero.connections
