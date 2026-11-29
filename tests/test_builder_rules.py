from paysignal import builder_rules as br
from tests.test_tiktok_api import H, PLAN, setup_publish, app  # noqa: F401


def camp(cid="C1", status="ACTIVE", countries=("AE",), budget=150, at=1, product="N6", offer="none"):
    return {"campaign_id": cid, "name": "Bynawi " + cid, "status": status, "countries": list(countries), "daily_budget": budget, "created_at": at,
            "product_focus": product, "offer": offer}


def test_cap_by_budget():
    assert [br.campaign_cap(b) for b in (50, 75, 100, 150, 200, 300, 400, 1000)] == [1, 1, 2, 2, 3, 3, 4, 4]


def test_default_is_consolidation():
    assert br.decide(["AE"], 150, [], "N6")["action"] == "create_new_campaign"            # nothing to reuse yet
    d = br.decide(["AE"], 100, [camp()], "N6")
    assert d["action"] == "create_adgroup_in_existing_campaign" and d["campaign"]["campaign_id"] == "C1"
    assert br.decide(["AE"], 100, [camp(status="DELETED")], "N6")["action"] == "create_new_campaign"
    assert br.decide(["AE"], 100, [camp()], "N6", force_new=True)["action"] == "create_new_campaign"


def test_other_market_gets_a_campaign_only_while_budget_allows():
    d = br.decide(["SA"], 50, [camp(budget=20)], "N6")                 # total 70 -> cap 1, one running: consolidate
    assert d["action"] == "create_adgroup_in_existing_campaign" and "consolidating" in d["reason"]
    d = br.decide(["SA"], 200, [camp(budget=150)], "N6")               # total 350 -> cap 4: a second market may have its own
    assert d["action"] == "create_new_campaign" and "market" in d["reason"]


def test_publish_into_existing_campaign_keeps_it_and_waits_for_go_live(app):  # noqa: F811
    c, st, ids = setup_publish(app)
    body = {"plan": PLAN, "media": {"0-0": f"media:{ids[0]}", "0-1": f"media:{ids[1]}"}, "landing_url": "bynawi.com",
            "pixel_id": "777", "event": "add_to_cart"}
    first = c.post("/campaign/shop/publish-tiktok", json=body, headers=H).json
    assert c.post("/campaign/shop/tiktok-launch/C1", json={"action": "live", "confirm": True}, headers=H).json["status"] == "ACTIVE"
    n_before = sum(1 for _, p, _, _ in st.tiktok_api_http.calls if p == "campaign/create")
    r = c.post("/campaign/shop/publish-tiktok", json={**body, "existing_campaign_id": "C1"}, headers=H)
    assert r.status_code == 200, r.json
    assert sum(1 for _, p, _, _ in st.tiktok_api_http.calls if p == "campaign/create") == n_before      # no new campaign
    g = [b for _, p, b, _ in st.tiktok_api_http.calls if p == "adgroup/create"][-1]
    assert g["campaign_id"] == "C1" and g["operation_status"] == "DISABLE"                               # never spends silently
    assert r.json["added_to_existing"] and r.json["status"] == "PAUSED" and r.json["adgroup_ids"] == ["G1"]
    assert len(st.tiktok_launches.get("shop", "C1")["ad_groups"]) == 2
    go = c.post("/campaign/shop/tiktok-launch/C1", json={"action": "live", "confirm": True, "adgroup_ids": ["G1"]}, headers=H)
    assert go.status_code == 200 and go.json["status"] == "ACTIVE"
    assert any(p == "adgroup/status/update" and b["operation_status"] == "ENABLE" for _, p, b, _ in st.tiktok_api_http.calls)
    assert c.post("/campaign/shop/publish-tiktok", json={**body, "existing_campaign_id": "NOPE"}, headers=H).status_code == 400


def test_different_product_or_offer_gets_its_own_campaign():
    d = br.decide(["AE"], 300, [camp(product="N°6 Extrait")], "All perfumes")           # the Bynawi case
    assert d["action"] == "create_new_campaign" and "product is different" in d["reason"]
    d = br.decide(["AE"], 400, [camp(product="N°6 Extrait", budget=100)], "All perfumes")
    assert d["action"] == "create_new_campaign" and "product is different" in d["reason"]
    d = br.decide(["AE"], 400, [camp(product="N6", budget=100)], "N6", "Free delivery")
    assert d["action"] == "create_new_campaign" and "offer is different" in d["reason"]
    legacy = camp(product=None, budget=100)
    d = br.decide(["AE"], 400, [legacy], "N6")
    assert d["action"] == "create_new_campaign" and "no product recorded" in d["reason"]
    assert br.decide(["AE"], 100, [camp(product=" n6 ")], "N6")["action"] == "create_adgroup_in_existing_campaign"   # same wording, any case


def test_builder_follows_tiktok_assistants_starter_setup(app):  # noqa: F811
    from paysignal import assistant
    plan = {"name": "x", "optimization": "nonsense", "targeting": {"countries": ["AE", "SA"], "age_min": 40},
            "ad_sets": [{"name": "UAE", "countries": ["ae"], "ads": []}, {"name": "GCC", "countries": ["SA", "KW", "xx-long"], "ads": []}, {"name": "no countries", "ads": []}]}
    assistant.tidy_tiktok(plan)
    assert plan["optimization"] == "purchase"                                    # purchase unless told otherwise
    assert [s["placements"] for s in plan["ad_sets"]] == ["Automatic"] * 3       # automatic placement
    assert [s["countries"] for s in plan["ad_sets"]] == [["AE"], ["SA", "KW"], ["AE", "SA"]]       # each ad group its own market
    assert plan["targeting"]["countries"] == ["AE", "SA", "KW"]                   # the campaign covers them all
    assert "Automatic Placement" in assistant.SYSTEM_TIKTOK and "UAE only" not in assistant.SYSTEM_TIKTOK.replace("targets the UAE only", "")


def test_publish_uses_automatic_placement_and_each_ad_groups_countries(app):  # noqa: F811
    c, st, ids = setup_publish(app)
    plan = {**PLAN, "targeting": {"countries": ["AE", "SA"], "age_min": 18}, "daily_budget": 200,
            "ad_sets": [{"name": "UAE", "budget_share": 0.5, "countries": ["AE"], "ads": PLAN["ad_sets"][0]["ads"][:1]},
                        {"name": "GCC", "budget_share": 0.5, "countries": ["SA"], "ads": PLAN["ad_sets"][0]["ads"][1:]}]}
    body = {"plan": plan, "media": {"0-0": f"media:{ids[0]}", "1-0": f"media:{ids[1]}"}, "landing_url": "bynawi.com", "pixel_id": "777", "event": "purchase"}
    assert c.post("/campaign/shop/publish-tiktok", json=body, headers=H).status_code == 200
    groups = [b for _, p, b, _ in st.tiktok_api_http.calls if p == "adgroup/create"]
    assert [g["placement_type"] for g in groups] == ["PLACEMENT_TYPE_AUTOMATIC"] * 2 and all("placements" not in g for g in groups)
    assert [g["location_ids"] for g in groups] == [["290557"], ["102358"]] and [g["bid_type"] for g in groups] == ["BID_TYPE_NO_BID"] * 2


def test_goals_other_than_sales_need_no_pixel_and_use_their_own_objective(app):  # noqa: F811
    c, st, ids = setup_publish(app)
    base = {**PLAN, "daily_budget": 100}
    for goal, objective, opt, billing in (("traffic", "TRAFFIC", "CLICK", "CPC"), ("video_views", "VIDEO_VIEWS", "VIDEO_VIEW", "CPV"), ("reach", "REACH", "REACH", "CPM")):
        st.tiktok_api_http.calls.clear()
        body = {"plan": {**base, "goal": goal}, "media": {"0-0": f"media:{ids[0]}", "0-1": f"media:{ids[1]}"}, "landing_url": "bynawi.com"}
        r = c.post("/campaign/shop/publish-tiktok", json=body, headers=H)
        assert r.status_code == 200, r.get_json()
        camp = [b for _, p, b, _ in st.tiktok_api_http.calls if p == "campaign/create"][0]
        grp = [b for _, p, b, _ in st.tiktok_api_http.calls if p == "adgroup/create"][0]
        assert camp["objective_type"] == objective and camp["operation_status"] == "DISABLE"
        assert grp["optimization_goal"] == opt and grp["billing_event"] == billing and "pixel_id" not in grp and "optimization_event" not in grp
        assert r.get_json()["goal"] == goal and r.get_json()["event"] == ""


def test_sales_still_needs_a_pixel_and_unknown_goals_are_refused(app):  # noqa: F811
    c, st, ids = setup_publish(app)
    body = {"plan": {**PLAN, "goal": "sales"}, "media": {"0-0": f"media:{ids[0]}", "0-1": f"media:{ids[1]}"}, "landing_url": "bynawi.com"}
    assert c.post("/campaign/shop/publish-tiktok", json=body, headers=H).status_code == 400            # no Pixel
    body["plan"]["goal"] = "world_domination"; body["pixel_id"] = "777"
    assert c.post("/campaign/shop/publish-tiktok", json=body, headers=H).status_code == 502
    assert c.post("/campaign/shop", json={"daily_budget": 100, "platform": "tiktok", "tiktok_goal": "nope"}, headers=H).status_code == 400


def test_tidy_tiktok_keeps_the_goal():
    from paysignal import assistant
    p = assistant.tidy_tiktok({"optimization": "purchase", "ad_sets": [{"name": "UAE", "ads": []}]}, "traffic")
    assert p["goal"] == "traffic" and p["objective"] == "TRAFFIC" and p["optimization"] == "traffic"
    assert assistant.tidy_tiktok({"ad_sets": []}, "bogus")["goal"] == "sales"


def test_fixed_settings_are_kept_exactly():
    from paysignal import assistant as a
    raw = {"name": "BYNAWI | Sales | UAE", "countries": ["ae", "xx", "SA"], "ad_groups": 2, "optimization": "add_to_cart",
           "ads": [{"headline": "H" * 60, "primary_text": "Your scent, delivered"}, {"headline": "", "primary_text": ""}]}
    fixed = a.clean_fixed(raw)
    assert fixed["countries"] == ["AE", "SA"] and fixed["ads"] == [{"headline": "H" * 40, "primary_text": "Your scent, delivered"}]
    ai_plan = {"name": "Something else", "optimization": "purchase", "targeting": {"countries": ["KW"]},
               "ad_sets": [{"name": "a", "countries": ["KW"], "ads": [{"headline": "x", "primary_text": "y"}]}]}
    plan = a.tidy_tiktok(ai_plan, "sales", fixed)
    assert plan["name"] == "BYNAWI | Sales | UAE" and plan["optimization"] == "add_to_cart"
    assert plan["targeting"]["countries"] == ["AE", "SA"] and len(plan["ad_sets"]) == 2
    for s in plan["ad_sets"]:
        assert s["countries"] == ["AE", "SA"] and s["placements"] == "Automatic"
        assert s["ads"][0]["headline"] == "H" * 40 and s["ads"][0]["primary_text"] == "Your scent, delivered" and len(s["ads"]) == 1


def test_no_fixed_settings_changes_nothing():
    from paysignal import assistant as a
    assert a.clean_fixed(None) == {} and a.clean_fixed({"ad_groups": 9, "optimization": "x"}) == {}
    p = a.tidy_tiktok({"name": "N", "ad_sets": [{"name": "a", "ads": []}]}, "sales", {})
    assert p["name"] == "N" and len(p["ad_sets"]) == 1


def test_tiktok_plan_has_no_film_text_and_research_failure_is_not_shown():
    from paysignal import assistant as a
    p = a.tidy_tiktok({"name": "N", "ad_sets": [{"name": "a", "ads": [{"headline": "h", "video_brief": "Film a hand spraying perfume"}]}]}, "sales", {})
    assert p["ad_sets"][0]["ads"][0]["video_brief"] == ""
    assert p["ad_sets"][0]["ads"][0]["why"] == "" and p["rationale"] == ""


def test_go_live_and_pause_say_who_did_it(app):  # noqa: F811
    c, st, ids = setup_publish(app)
    body = {"plan": PLAN, "media": {"0-0": f"media:{ids[0]}", "0-1": f"media:{ids[1]}"}, "landing_url": "bynawi.com", "pixel_id": "777", "event": "purchase"}
    cid = c.post("/campaign/shop/publish-tiktok", json=body, headers=H).json["campaign_id"]
    assert c.post(f"/campaign/shop/tiktok-launch/{cid}", json={"action": "live", "confirm": True}, headers=H).status_code == 200
    assert c.post(f"/campaign/shop/tiktok-launch/{cid}", json={"action": "pause"}, headers=H).status_code == 200
    texts = [i["text"] for i in c.get("/activity/shop", headers=H).json["items"]]
    assert any("was switched on by the business access key" in t for t in texts)
    assert any("was paused by the business access key" in t for t in texts)
