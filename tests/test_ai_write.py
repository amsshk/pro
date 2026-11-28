import json

from tests.test_tiktok_api import H, PLAN, setup_publish, app  # noqa: F401


def mk(c, scope):
    r = c.post("/ai-access/shop", json={"label": "My Claude", "scope": scope}, headers=H)
    assert r.status_code == 200 and r.json["scope"] == scope
    return r.json["key"]


def rpc(c, k, method, params=None):
    return c.post("/ai/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers={"X-ProAds-Key": k})


def call(c, k, name, args):
    r = rpc(c, k, "tools/call", {"name": name, "arguments": args}).json
    return r["result"].get("isError", False), json.loads(r["result"]["content"][0]["text"])


def publish(c, st, ids):
    body = {"plan": PLAN, "media": {"0-0": f"media:{ids[0]}", "0-1": f"media:{ids[1]}"}, "landing_url": "bynawi.com", "pixel_id": "777", "event": "add_to_cart"}
    assert c.post("/campaign/shop/publish-tiktok", json=body, headers=H).status_code == 200


def test_full_key_can_only_plan_publish_pause_and_resume(app):  # noqa: F811
    c, st, ids = setup_publish(app)
    publish(c, st, ids)
    r = mk(c, "read"), mk(c, "full")
    read, full = r
    names = lambda k: {t["name"] for t in rpc(c, k, "tools/list").json["result"]["tools"]}
    assert names(read) == {"proads_overview", "tiktok_campaigns", "proads_campaigns", "recent_orders", "shopify_totals"}
    assert names(full) == names(read) | {"pause_campaign", "resume_campaign", "plan_campaign", "publish_campaign"}          # nothing else, ever
    camps = call(c, full, "proads_campaigns", {})[1]["campaigns"]
    assert camps and camps[0]["platform"] == "tiktok" and camps[0]["id"] == "C1"
    # a read key can neither see nor call the write tools
    assert "error" in rpc(c, read, "tools/call", {"name": "pause_campaign", "arguments": {"platform": "tiktok", "campaign_id": "C1"}}).json
    assert c.post("/ai/v1/pause_campaign", json={"platform": "tiktok", "campaign_id": "C1"}, headers={"Authorization": "Bearer " + read}).status_code == 403
    # resuming spends money: needs confirm
    err, out = call(c, full, "resume_campaign", {"platform": "tiktok", "campaign_id": "C1"})
    assert err and "confirm" in out["error"]
    err, out = call(c, full, "resume_campaign", {"platform": "tiktok", "campaign_id": "C1", "confirm": True})
    assert not err and out["status"] == "ACTIVE"
    assert st.tiktok_launches.get("shop", "C1")["status"] == "ACTIVE"
    err, out = call(c, full, "pause_campaign", {"platform": "tiktok", "campaign_id": "C1"})
    assert not err and out["status"] == "PAUSED" and st.tiktok_launches.get("shop", "C1")["status"] == "PAUSED"
    # only its own business's campaigns, and the change is listed on Home
    err, out = call(c, full, "pause_campaign", {"platform": "tiktok", "campaign_id": "NOT-MINE"})
    assert err and not out["ok"]
    texts = [i["text"] for i in c.get("/activity/shop", headers=H).json["items"]]
    assert any("My Claude" in t and "paused" in t for t in texts) and any("turned on" in t for t in texts)


def test_old_keys_stay_read_only_and_listing_shows_the_scope(app):  # noqa: F811
    c = app.test_client()
    k = c.post("/ai-access/shop", json={"label": "x"}, headers=H).json
    assert k["scope"] == "read"
    c.post("/ai-access/shop", json={"label": "w", "scope": "full"}, headers=H)
    assert [x["scope"] for x in c.get("/ai-access/shop", headers=H).json["keys"]] == ["read", "full"]
    assert "pause_campaign" not in c.get("/ai/openapi.json").json["paths"].__str__()
    assert "/ai/v1/pause_campaign" in c.get("/ai/openapi.json?access=write").json["paths"]


def test_full_key_publishes_a_planned_campaign_paused_and_nothing_spends(app):  # noqa: F811
    c, st, ids = setup_publish(app)
    full, read = mk(c, "full"), mk(c, "read")
    did = st.drafts.add("shop", {"platform": "tiktok", "plan": PLAN, "placement": None})
    assert "error" in rpc(c, read, "tools/call", {"name": "publish_campaign", "arguments": {"draft_id": did}}).json
    err, out = call(c, full, "publish_campaign", {"draft_id": "nope"})
    assert err and not out["ok"]
    err, out = call(c, full, "publish_campaign", {"draft_id": did, "pixel_id": "777", "landing_url": "bynawi.com"})
    assert not err, out
    assert out["status"] == "PAUSED" and out["campaign_id"]
    created = [b for _, p, b, _ in st.tiktok_api_http.calls if p == "campaign/create"][-1]
    assert created["operation_status"] == "DISABLE"                       # never spends until resume_campaign with confirm
    assert st.tiktok_launches.get("shop", out["campaign_id"]) is not None
    texts = [i["text"] for i in c.get("/activity/shop", headers=H).json["items"]]
    assert any("published the TikTok campaign" in t and "nothing spending" in t for t in texts)
