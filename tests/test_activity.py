from datetime import datetime, timedelta, timezone

import pytest

from paysignal import ads_watch
from paysignal.models import Payment
from paysignal.server import create_app

KEY = "act-test-key-0123456789"
H = {"X-API-Key": KEY}


@pytest.fixture
def st(tmp_path):
    a = create_app({"shop": {"api_key": KEY, "name": "Bynawi", "currency": "AED"}}, str(tmp_path / "t.db"), start_worker=False)
    return a, a.extensions["paysignal"]


def test_only_statuses_proads_can_word_are_reported():
    g = lambda s: {"id": "1", "name": "AG", "campaign": "C", "status": s}
    low = ads_watch.problems([g("ADGROUP_STATUS_BALANCE_EXCEED")])
    assert low[0]["billing"] is True and "balance" in low[0]["text"]
    assert ads_watch.problems([g("ADGROUP_STATUS_DELIVERY_OK"), g("ADGROUP_STATUS_SOMETHING_NEW")]) == []     # normal or unknown: nothing shown
    assert ads_watch.problems([g("ADGROUP_STATUS_BUDGET_EXCEED")])[0]["billing"] is False


def test_feed_lists_recorded_facts_and_counts_them(st):
    app, s = st
    c = app.test_client()
    now = datetime.now(timezone.utc)
    s.ingest("shop", [Payment(client_id="shop", source="stripe", external_id="ch_1", kind="purchase", amount=965.0, currency="AED", occurred_at=now, email="a@b.com"),
                      Payment(client_id="shop", source="shopify", external_id="77", kind="purchase", amount=965.0, currency="AED", occurred_at=now, email="a@b.com")])
    s.tiktok.db.execute("INSERT INTO tiktok_delivered (client_id, pixel_code, event_id, sent_at, status, reason) VALUES ('shop','px','e1',?, 'accepted', NULL)", (int(now.timestamp()),))
    s.tiktok.db.execute("INSERT INTO tiktok_delivered (client_id, pixel_code, event_id, sent_at, status, reason) VALUES ('shop','px','e2',?, 'refunded', 'refunded before it was sent')", (int(now.timestamp()),))
    s.tiktok.db.execute("INSERT INTO tiktok_delivered (client_id, pixel_code, event_id, sent_at, status, reason) VALUES ('shop','px','e3',?, 'rejected', 'bad pixel')", (int(now.timestamp()),))
    s.client_mails.mark("shop", "tt_balance", "2026-11-28")
    s.client_mails.mark("shop", "installed", "x")                     # internal marker: never shown
    s.tiktok_launches.add("shop", {"campaign_id": "c1", "name": "Perfume", "status": "ACTIVE"})
    s.store.db.commit()
    r = c.get("/activity/shop", headers=H).json
    texts = [i["text"] for i in r["items"]]
    assert any("Sent 1 paid order to TikTok" in t for t in texts)
    assert any("Kept 1 refunded order out of TikTok" in t for t in texts)
    assert any("TikTok did not accept 1 paid order: bad pixel" in t for t in texts)
    assert any("Emailed you: TikTok stopped delivering because the ad account balance ran out" in t for t in texts)
    assert any("Built and published the TikTok campaign \"Perfume\"" in t for t in texts)
    assert any("Counted one sale once" in t for t in texts)
    assert not any("installed" in t for t in texts)
    assert r["counts"] == {"tiktok_accepted": 1, "meta_accepted": 0, "campaigns": 1, "emails": 1, "kept_out": 2}


def test_billing_stop_shows_as_attention_with_the_email_time(st):
    import time
    app, s = st
    c = app.test_client()
    assert c.get("/activity/shop", headers=H).json["attention"] == []
    bad = ads_watch.problems([{"id": "9", "name": "AG1", "campaign": "Perfume", "status": "ADGROUP_STATUS_BALANCE_EXCEED"}])
    s.ads_cache[("ttgroups", "shop")] = (time.time(), bad)
    a = c.get("/activity/shop", headers=H).json["attention"]
    assert a[0]["billing"] and "balance" in a[0]["text"] and "emailed_at" not in a[0]
    s.client_mails.mark("shop", "tt_balance", "2026-11-28")
    assert "emailed_at" in c.get("/activity/shop", headers=H).json["attention"][0]
    s.ads_cache[("ttgroups", "shop")] = (time.time() - 7200, bad)                    # last check too old: not claimed
    assert c.get("/activity/shop", headers=H).json["attention"] == []


def _connected(tmp_path, monkeypatch, status):
    import sys
    sys.path.insert(0, "tests")
    import test_tiktok_api as T
    from urllib.parse import parse_qs, urlparse
    monkeypatch.setenv("PROADS_SECRET_KEY", "k" * 44)
    monkeypatch.setenv("TIKTOK_APP_ID", "7708410175098454037")
    monkeypatch.setenv("TIKTOK_APP_SECRET", "s3cret")

    class Fake(T.FakeTikTok):
        def get(self, url, params=None, headers=None, timeout=None):
            if "adgroup/get" in url:
                return T.R({"code": 0, "data": {"page_info": {"page": 1, "total_page": 1}, "list": [
                    {"adgroup_id": "88", "adgroup_name": "AG1", "campaign_name": "Perfume", "operation_status": "ENABLE",
                     "secondary_status": status, "skip_learning_phase": False, "create_time": "2026-11-01 10:00:00"}]}})
            return super().get(url, params, headers, timeout)
    a = create_app({"shop": {"api_key": KEY, "name": "Bynawi", "currency": "AED", "email": "client@example.com"}}, str(tmp_path / "w.db"), start_worker=False)
    s = a.extensions["paysignal"]
    s.tiktok_api_http = Fake()
    c = a.test_client()
    url = c.post("/tiktok/connect/shop", headers=H).json["url"]
    q = parse_qs(urlparse(url).query)
    c.get("/tiktok/callback", query_string={"auth_code": "good", "state": q["state"][0]})
    c.post("/tiktok/shop/advertiser", json={"advertiser_id": "7651683849232695297"}, headers=H)
    return a, s, c


def test_watcher_records_a_billing_stop_even_without_email_set_up(tmp_path, monkeypatch):
    a, s, c = _connected(tmp_path, monkeypatch, "ADGROUP_STATUS_BALANCE_EXCEED")
    s.tiktok_watch_all()
    feed = c.get("/activity/shop", headers=H).json
    assert feed["attention"] and feed["attention"][0]["billing"]
    assert any("TikTok shows the ad group \"AG1\" (Perfume) as stopped: the TikTok ad account balance ran out" in i["text"] for i in feed["items"])
    s.tiktok_watch_all()                                             # seeing it again does not repeat the line
    assert sum("AG1" in i["text"] for i in c.get("/activity/shop", headers=H).json["items"]) == 1


def test_watcher_emails_the_client_and_the_feed_shows_it(tmp_path, monkeypatch):
    from paysignal import mailer
    sent = []
    monkeypatch.setattr(mailer, "available", lambda: True)
    monkeypatch.setattr(mailer, "send_checked", lambda to, subject, text, html=None: (sent.append((to, subject)) or (True, "")))
    a, s, c = _connected(tmp_path, monkeypatch, "ADGROUP_STATUS_BALANCE_EXCEED")
    s.tiktok_watch_all()
    import time as _t
    deadline = _t.time() + 3
    while not any("balance" in x[1].lower() or "stopped" in x[1].lower() or "tiktok" in x[1].lower() for x in sent) and _t.time() < deadline:
        _t.sleep(0.05)
    assert any(to == "client@example.com" for to, _ in sent), sent
    feed = c.get("/activity/shop", headers=H).json
    assert any("Emailed you: TikTok stopped delivering" in i["text"] for i in feed["items"])
    assert "emailed_at" in feed["attention"][0]


def test_normal_delivery_shows_nothing(tmp_path, monkeypatch):
    a, s, c = _connected(tmp_path, monkeypatch, "ADGROUP_STATUS_DELIVERY_OK")
    s.tiktok_watch_all()
    assert c.get("/activity/shop", headers=H).json["attention"] == []


def test_tiktok_sales_lists_other_orders(st):
    app, s = st
    now = datetime.now(timezone.utc)
    def pay(i, **kw):
        base = dict(source="shopify", external_id=f"o{i}", client_id="shop", kind="purchase", amount=100.0, currency="AED", occurred_at=now - timedelta(days=1), email=f"b{i}@x.com")
        base.update(kw)
        s.store.add(Payment(**base))
    pay(1, utm_source="tiktok", utm_medium="paid", utm_campaign="C", utm_content="9")
    pay(2, fbclid="x")
    pay(3, gclid="g")
    pay(4)
    r = app.test_client().get("/tiktok/shop/sales?days=30", headers=H).get_json()
    assert r["total"]["orders"] == 1 and r["others"] == {"meta": 1, "google": 1, "unknown": 1}


def test_owner_home_counts_the_events_proads_sent_for_itself(tmp_path):
    a = create_app({"pro": {"api_key": KEY, "name": "ProAds", "currency": "AED", "admin": True}}, str(tmp_path / "t.db"), start_worker=False)
    s = a.extensions["paysignal"]
    ev = {"event_id": "proads:first:inv1", "event_name": "Purchase", "event_time": int(datetime.now(timezone.utc).timestamp()), "user_data": {}}
    assert s.delivery.queued("proads", ev)
    s.delivery.result("proads:first:inv1", {"status": 200, "body": {"events_received": 1, "fbtrace_id": "t"}})
    r = a.test_client().get("/proads-results/pro", headers=H).get_json()
    assert r["meta_sent_total"] == 1 and r["sent_meta"] == 1


def test_shopify_totals_cover_every_order_not_only_the_last_30(st):
    from tests.test_ai_access import make_key, bearer
    app, s = st
    c = app.test_client()
    base = datetime(2026, 8, 3, 12, tzinfo=timezone.utc)
    pays = [Payment(client_id="shop", source="shopify", external_id=f"o{i}", kind="purchase", amount=100.0 + i, currency="AED",
                    occurred_at=base + timedelta(days=i * 3), email=f"b{i}@x.com") for i in range(40)]
    pays.append(Payment(client_id="shop", source="stripe", external_id="ch_x", kind="purchase", amount=999.0, currency="AED", occurred_at=base, email="s@x.com"))
    s.ingest("shop", pays)
    s.store.db.commit()
    k = make_key(c, "shop", KEY)["key"]
    out = c.get("/ai/v1/shopify", headers=bearer(k)).json
    assert out["orders"] == 40 and out["revenue"] == sum(100 + i for i in range(40))      # all 40, the Stripe one is not Shopify
    assert out["first_order"] == "2026-08-03" and out["last_order"] == (base + timedelta(days=117)).date().isoformat()
    assert sum(m["orders"] for m in out["by_month_utc"]) == 40 and out["by_month_utc"][0]["month"] == "2026-08"
    assert "No Shopify store is connected" in out["history_limit"]            # said plainly: these arrived without a connected store


def test_shopify_summary_counts_the_period_not_just_since_signup(st):
    app, s = st
    c = app.test_client()
    now = datetime.now(timezone.utc)
    s.ingest("shop", [Payment(client_id="shop", source="shopify", external_id="n1", kind="purchase", amount=300.0, currency="AED", occurred_at=now - timedelta(days=2), email="a@x.com"),
                      Payment(client_id="shop", source="shopify", external_id="n2", kind="purchase", amount=200.0, currency="AED", occurred_at=now - timedelta(days=20), email="b@x.com")])
    s.store.db.commit()
    week = c.get("/shopify-summary/shop?period=7", headers=H).json
    assert week["orders"] == 1 and week["revenue"] == 300.0
    every = c.get("/shopify-summary/shop", headers=H).json
    assert every["orders"] == 2 and every["revenue"] == 500.0 and every["first_order"] == (now - timedelta(days=20)).date().isoformat()
    assert c.get("/shopify-summary/shop").status_code == 401


def test_a_daily_budget_that_was_spent_is_not_a_problem_but_a_total_budget_is():
    g = lambda mode: {"id": "1", "name": "AG", "campaign": "C", "status": "ADGROUP_STATUS_BUDGET_EXCEED", "budget_mode": mode}
    assert ads_watch.problems([g("BUDGET_MODE_DAY")]) == []                     # spent today's budget: it starts again tomorrow
    assert ads_watch.problems([g("BUDGET_MODE_TOTAL")])[0]["text"].startswith("stopped")
    assert ads_watch.problems([g("")])[0]["text"].startswith("stopped")         # budget type unknown: keep saying so, never guess it away
    assert ads_watch.problems([{**g("BUDGET_MODE_DAY"), "status": "ADGROUP_STATUS_BALANCE_EXCEED"}])[0]["billing"] is True    # an empty balance always counts


def test_a_fixed_problem_stops_looking_like_an_alert_and_the_feed_has_a_period(st):
    import time
    app, s = st
    c = app.test_client()
    s.activity.log("shop", "tt_problem", 'TikTok shows the ad group "Perfume" (Camp) as stopped: its daily or total budget is used up.', "1:x:2026-11-28")
    s.ads_cache[("ttgroups", "shop")] = (time.time(), [])                          # checked just now: nothing wrong
    items = c.get("/activity/shop", headers=H).json["items"]
    line = [i for i in items if "Perfume" in i["text"]][0]
    assert line["kind"] == "kept" and "isn't showing that any more" in line["text"]
    s.ads_cache[("ttgroups", "shop")] = (time.time(), [{"adgroup": "Perfume", "campaign": "Camp", "text": "stopped: its daily or total budget is used up", "billing": False, "id": "1"}])
    assert [i for i in c.get("/activity/shop", headers=H).json["items"] if "Perfume" in i["text"]][0]["kind"] == "problem"      # still true: still an alert
    now = datetime.now(timezone.utc)
    s.ingest("shop", [Payment(client_id="shop", source="shopify", external_id="old", kind="purchase", amount=50.0, currency="AED", occurred_at=now - timedelta(days=40), email="a@x.com")])
    s.tiktok.db.execute("INSERT INTO tiktok_delivered (client_id, pixel_code, event_id, sent_at, status, reason) VALUES ('shop','px','old1',?, 'accepted', NULL)", (int((now - timedelta(days=40)).timestamp()),))
    s.tiktok.db.commit()
    assert c.get("/activity/shop?period=30", headers=H).json["counts"]["tiktok_accepted"] == 0
    assert c.get("/activity/shop", headers=H).json["counts"]["tiktok_accepted"] == 1


def test_core_counts_the_last_24_hours_whatever_period_is_picked(st):
    app, s = st
    c = app.test_client()
    now = datetime.now(timezone.utc)
    s.ingest("shop", [Payment(client_id="shop", source="shopify", external_id="y1", kind="purchase", amount=50.0, currency="AED", occurred_at=now - timedelta(hours=10), email="a@x.com")])
    s.tiktok.db.execute("INSERT INTO tiktok_delivered (client_id, pixel_code, event_id, sent_at, status, reason) VALUES ('shop','px','y1',?, 'accepted', NULL)", (int((now - timedelta(hours=10)).timestamp()),))
    s.tiktok.db.commit()
    for period in ("", "7", "today"):
        r = c.get("/activity/shop?period=" + period, headers=H).json
        assert r["last24"] >= 1, period


def test_return_is_per_platform_and_never_mixes_meta_sales_into_tiktok_spend():
    from paysignal import proads_results as pr
    from types import SimpleNamespace as N
    now = datetime.now(timezone.utc)
    mk = lambda cid, amt, **k: N(amount=amt, occurred_at=now, ttclid=k.get("tt"), fbclid=k.get("fb"), utm_source=None, utm_medium=None, gclid=None, external_id=cid)
    buys = [mk("1", 500, tt="x"), mk("2", 500, fb="y"), mk("3", 500, fb="z")]
    spend = {"spend": 1000.0, "clicks": 9, "known": True,
             "by_platform": {"tiktok": {"spend": 1000.0, "clicks": 9, "known": True}, "meta": {"spend": 0.0, "clicks": 0, "known": False}}}
    r = pr.build(buys, lambda p: 0.0, None, [], spend, {}, None)
    assert r["by_platform"]["tiktok"]["back_per_1"] == 0.5          # TikTok sales over TikTok spend only
    assert r["back_per_1"] == 0.5 and r["left_out"] == {"meta": {"orders": 2, "money": 1000.0}}
    assert r["cost_per_order"] == 1000.0


def test_audit_order_breakdown_adds_up(st):
    app, s = st
    c = app.test_client()
    now = datetime.now(timezone.utc)
    s.ingest("shop", [Payment(client_id="shop", source="shopify", external_id="1", kind="purchase", amount=100.0, currency="AED", occurred_at=now, email="a@b.com"),
                      Payment(client_id="shop", source="shopify", external_id="2", kind="purchase", amount=100.0, currency="AED", occurred_at=now, email="c@b.com"),
                      Payment(client_id="shop", source="stripe", external_id="ch_9", kind="purchase", amount=50.0, currency="AED", occurred_at=now, email="d@b.com"),
                      Payment(client_id="shop", source="shopify", external_id="2r", kind="refund", amount=100.0, currency="AED", occurred_at=now, refund_of="2")])
    ob = c.get("/audit/shop", headers=H).json["orders_vs_shopify"]
    assert ob["shopify_paid"] == 1 and ob["shopify_refunded"] == 1 and ob["other"] == {"Stripe": 1} and ob["total"] == 3
    assert ob["shopify_paid"] + ob["shopify_refunded"] + ob["other_paid"] + ob["other_refunded"] == ob["total"]
