import pytest

from paysignal.server import create_app

KEY = "ai-test-key-0123456789"
H = {"X-API-Key": KEY}


@pytest.fixture
def app(tmp_path):
    return create_app({"shop": {"api_key": KEY, "name": "Bynawi", "currency": "AED"},
                       "other": {"api_key": "other-key-0123456789abc", "name": "Other", "currency": "AED"}},
                      str(tmp_path / "t.db"), start_worker=False)


def make_key(c, who="shop", key=KEY):
    r = c.post(f"/ai-access/{who}", json={"label": "ChatGPT"}, headers={"X-API-Key": key})
    assert r.status_code == 200
    return r.json


def bearer(k):
    return {"Authorization": "Bearer " + k}


def test_key_is_shown_once_stored_hashed_and_reads_only_its_own_business(app):
    c = app.test_client()
    k = make_key(c)
    assert k["key"].startswith("pak_")
    raw = app.extensions["paysignal"].store.db.execute("SELECT key_hash FROM ai_keys").fetchone()[0]
    assert k["key"] not in raw
    listing = c.get("/ai-access/shop", headers=H).json
    assert [x["label"] for x in listing["keys"]] == ["ChatGPT"] and k["key"] not in str(listing)
    for path in ("/ai/v1/overview", "/ai/v1/orders", "/ai/v1/tiktok"):
        r = c.get(path, headers=bearer(k["key"]))
        assert r.status_code == 200, path
    assert "orders" in c.get("/ai/v1/orders", headers=bearer(k["key"])).json


def test_ai_key_cannot_do_anything_else(app):
    c = app.test_client()
    k = make_key(c)["key"]
    assert c.get("/status/shop", headers={"X-API-Key": k}).status_code == 401       # not a sign-in key
    assert c.get("/status/shop", headers=bearer(k)).status_code == 401
    assert c.post("/ai-access/shop", json={}, headers=bearer(k)).status_code == 401  # can't mint more keys
    assert c.get("/ai/v1/campaign-publish", headers=bearer(k)).status_code == 404
    assert c.post("/ai/v1/overview", headers=bearer(k)).status_code in (404, 405)       # read calls can't be posted to
    assert c.post("/ai/v1/pause_campaign", json={"platform": "tiktok", "campaign_id": "C1"}, headers=bearer(k)).status_code == 403   # a read key can't write


def test_wrong_missing_and_revoked_keys_are_refused(app):
    c = app.test_client()
    assert c.get("/ai/v1/overview").status_code == 401
    assert c.get("/ai/v1/overview", headers=bearer("pak_nope")).status_code == 401
    k = make_key(c)
    assert c.get("/ai/v1/overview", headers=bearer(k["key"])).status_code == 200
    assert c.post(f"/ai-access/shop/{k['id']}/revoke", headers=H).json == {"ok": True}
    assert c.get("/ai/v1/overview", headers=bearer(k["key"])).status_code == 401
    # a business can't revoke or list another business's keys
    other = make_key(c, "other", "other-key-0123456789abc")
    assert c.post(f"/ai-access/shop/{other['id']}/revoke", headers=H).json == {"ok": False}
    assert c.get("/ai/v1/overview", headers=bearer(other["key"])).status_code == 200


def test_limit_of_five_and_lockout_after_wrong_keys(app):
    c = app.test_client()
    for _ in range(5):
        make_key(c)
    assert c.post("/ai-access/shop", json={}, headers=H).status_code == 400
    codes = [c.get("/ai/v1/overview", headers=bearer("pak_bad" + str(i))).status_code for i in range(8)]
    assert 429 in codes


def test_openapi_for_chatgpt_and_mcp_for_claude(app):
    c = app.test_client()
    spec = c.get("/ai/openapi.json").json
    assert spec["openapi"].startswith("3.") and set(spec["paths"]) == {"/ai/v1/overview", "/ai/v1/tiktok", "/ai/v1/orders", "/ai/v1/campaigns", "/ai/v1/shopify"}
    assert all("get" in v and "post" not in v for v in spec["paths"].values())
    k = make_key(c)["key"]
    rpc = lambda m, p=None, i=1: c.post("/ai/mcp", json={"jsonrpc": "2.0", "id": i, "method": m, "params": p or {}}, headers=bearer(k))
    assert c.post("/ai/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401
    assert rpc("initialize", {"protocolVersion": "2025-03-26"}).json["result"]["serverInfo"]["name"] == "proads"
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert c.post("/ai/mcp", json=body, headers={"X-ProAds-Key": k}).status_code == 200      # apps that reserve "Authorization"
    assert c.post("/ai/mcp/" + k, json=body).status_code == 200                              # apps with only an address field
    assert c.post("/ai/mcp/wrong-key", json=body).status_code == 401
    tools = rpc("tools/list").json["result"]["tools"]
    assert {t["name"] for t in tools} == {"proads_overview", "tiktok_campaigns", "recent_orders", "proads_campaigns", "shopify_totals"}
    assert all(t["annotations"]["readOnlyHint"] for t in tools)
    out = rpc("tools/call", {"name": "recent_orders", "arguments": {}}).json["result"]
    assert out["content"][0]["type"] == "text" and "orders" in out["content"][0]["text"]
    assert rpc("tools/call", {"name": "publish_campaign"}).json["error"]["code"] == -32602
    assert c.post("/ai/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=bearer(k)).status_code == 202


def test_owner_key_reads_other_businesses_but_nobody_else_can(tmp_path):
    a = create_app({"pro": {"api_key": "owner-key-0123456789abcd", "name": "ProAds", "currency": "AED", "admin": True},
                    "shop": {"api_key": KEY, "name": "Bynawi", "currency": "AED"}}, str(tmp_path / "t.db"), start_worker=False)
    c = a.test_client()
    owner = make_key(c, "pro", "owner-key-0123456789abcd")["key"]
    client = make_key(c)["key"]
    rpc = lambda k, m, p=None: c.post("/ai/mcp", json={"jsonrpc": "2.0", "id": 1, "method": m, "params": p or {}}, headers=bearer(k)).json
    assert "list_businesses" in {t["name"] for t in rpc(owner, "tools/list")["result"]["tools"]}
    assert "list_businesses" not in {t["name"] for t in rpc(client, "tools/list")["result"]["tools"]}
    assert "list_businesses" not in {t["name"] for t in rpc(client, "tools/list")["result"]["tools"]}
    ids = {b["id"] for b in c.get("/ai/v1/businesses", headers=bearer(owner)).json["businesses"]}
    assert "shop" in ids
    assert c.get("/ai/v1/overview?business=shop", headers=bearer(owner)).status_code == 200
    assert c.get("/ai/v1/overview?business=nope", headers=bearer(owner)).status_code == 404
    assert c.get("/ai/v1/businesses", headers=bearer(client)).status_code == 403
    assert c.get("/ai/v1/overview?business=pro", headers=bearer(client)).status_code == 403       # a client can never read another business
