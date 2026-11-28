import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest

from paysignal.server import create_app

KEY = "oauth-test-key-0123456789"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture
def app(tmp_path):
    return create_app({"shop": {"api_key": KEY, "name": "Bynawi", "currency": "AED"}}, str(tmp_path / "t.db"), start_worker=False)


def pkce():
    v = "v" * 50
    return v, base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


def session(c):
    return {"X-API-Key": c.post("/auth/login", json={"login": "shop", "password": KEY}).json["token"]}


def register(c):
    r = c.post("/oauth/register", json={"client_name": "Claude", "redirect_uris": [REDIRECT]})
    assert r.status_code == 201
    return r.json["client_id"]


def approve(c, cid, challenge, scope):
    r = c.post("/oauth/approve", json={"client_id": cid, "redirect_uri": REDIRECT, "code_challenge": challenge, "state": "xyz", "scope": scope}, headers=session(c))
    assert r.status_code == 200, r.json
    q = parse_qs(urlsplit(r.json["redirect"]).query)
    assert q["state"] == ["xyz"]
    return q["code"][0]


def token(c, cid, code, verifier):
    return c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": cid, "redirect_uri": REDIRECT, "code_verifier": verifier})


def test_discovery_and_401_points_to_sign_in(app):
    c = app.test_client()
    r = c.post("/ai/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401 and "oauth-protected-resource" in r.headers["WWW-Authenticate"]
    meta = c.get("/.well-known/oauth-authorization-server").json
    assert meta["code_challenge_methods_supported"] == ["S256"] and meta["registration_endpoint"].endswith("/oauth/register")
    assert c.get("/.well-known/oauth-protected-resource").json["resource"].endswith("/ai/mcp")
    for _ in range(12):                                          # bare probes never lock anyone out
        c.post("/ai/mcp", json={})
    assert c.post("/ai/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Authorization": "Bearer pak_x"}).status_code == 401


def test_whole_flow_gives_a_key_with_the_chosen_level(app):
    c = app.test_client()
    cid = register(c)
    verifier, challenge = pkce()
    page = c.get("/oauth/authorize", query_string={"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT, "code_challenge": challenge,
                                                   "code_challenge_method": "S256", "state": "xyz"})
    assert page.status_code == 200 and b"Read only" in page.data and b"Full access" in page.data
    t = token(c, cid, approve(c, cid, challenge, "read"), verifier).json
    assert t["token_type"] == "Bearer" and t["access_token"].startswith("pak_") and t["scope"] == "read"
    tools = c.post("/ai/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={"Authorization": "Bearer " + t["access_token"]}).json["result"]["tools"]
    assert "pause_campaign" not in {x["name"] for x in tools}
    full = token(c, cid, approve(c, cid, challenge, "full"), verifier).json
    tools = c.post("/ai/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={"Authorization": "Bearer " + full["access_token"]}).json["result"]["tools"]
    assert "publish_campaign" in {x["name"] for x in tools}
    assert [k["scope"] for k in c.get("/ai-access/shop", headers=session(c)).json["keys"]] == ["read", "full"]      # removable in Connect your AI


def test_codes_work_once_need_pkce_and_exact_redirect(app):
    c = app.test_client()
    cid = register(c)
    verifier, challenge = pkce()
    code = approve(c, cid, challenge, "read")
    assert token(c, cid, code, "w" * 50).status_code == 400                  # wrong verifier kills the code
    assert token(c, cid, code, verifier).status_code == 400
    code = approve(c, cid, challenge, "read")
    assert token(c, cid, code, verifier).status_code == 200
    assert token(c, cid, code, verifier).status_code == 400                  # used
    # an address nobody registered gets nothing, and no redirect
    bad = c.get("/oauth/authorize", query_string={"response_type": "code", "client_id": cid, "redirect_uri": "https://evil.example/cb", "code_challenge": challenge})
    assert bad.status_code == 400
    assert c.post("/oauth/register", json={"client_name": "x", "redirect_uris": ["http://evil.example/cb"]}).status_code == 400
    # approving needs a real sign-in
    assert c.post("/oauth/approve", json={"client_id": cid, "redirect_uri": REDIRECT, "code_challenge": challenge}).status_code == 401
