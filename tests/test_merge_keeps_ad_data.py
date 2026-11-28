from datetime import datetime, timezone

from paysignal import proads_results
from paysignal.models import Payment
from paysignal.server import create_app

T = datetime(2026, 11, 28, 8, 38, tzinfo=timezone.utc)


def mk(src, ext, **kw):
    return Payment(client_id="shop", source=src, external_id=ext, kind="purchase", amount=965.0, currency="AED", occurred_at=T,
                   email="a@b.com", **kw)


def stored(st, src, ext):
    return next(p for p in st.store.purchases("shop") if p.source == src and p.external_id == ext)


def make(tmp_path):
    a = create_app({"shop": {"api_key": "k" * 24, "name": "S", "currency": "AED"}}, str(tmp_path / "t.db"), start_worker=False)
    return a.extensions["paysignal"]


def test_stripe_first_then_shopify_keeps_the_tiktok_click(tmp_path):
    st = make(tmp_path)
    st.ingest("shop", [mk("stripe", "ch_1")])
    st.ingest("shop", [mk("shopify", "5001", ttclid="E.C.abc", utm_source="tiktok", utm_medium="paid")])
    assert len(st.store.purchases("shop")) == 1
    p = stored(st, "stripe", "ch_1")
    assert p.ttclid == "E.C.abc" and proads_results.from_ads(p) == "tiktok"


def test_shopify_first_then_stripe_is_unchanged(tmp_path):
    st = make(tmp_path)
    st.ingest("shop", [mk("shopify", "5001", ttclid="E.C.abc")])
    st.ingest("shop", [mk("stripe", "ch_1")])
    assert len(st.store.purchases("shop")) == 1 and stored(st, "shopify", "5001").ttclid == "E.C.abc"


def test_sale_merged_before_the_fix_heals_on_the_next_import(tmp_path):
    st = make(tmp_path)
    st.ingest("shop", [mk("stripe", "ch_1")])
    st.ingest("shop", [mk("shopify", "5001")])                      # merged, no ad data on either (as it was before)
    assert stored(st, "stripe", "ch_1").ttclid is None
    st.ingest("shop", [mk("shopify", "5001", ttclid="E.C.abc")])    # Shopify import runs again, now with the journey
    assert stored(st, "stripe", "ch_1").ttclid == "E.C.abc"


def test_google_click_is_never_credited_to_tiktok_or_meta(tmp_path):
    g = mk("shopify", "5002", gclid="Cj0KCQ", utm_source="tiktok", utm_medium="paid")
    assert proads_results.from_ads(g) is None
    both = mk("shopify", "5003", gclid="Cj0KCQ", ttclid="E.C.abc")
    assert proads_results.from_ads(both) == "tiktok"


def test_new_sale_clears_every_cached_screen_for_that_business(tmp_path):
    st = make(tmp_path)
    st.ads_cache[("results", "shop")] = (1.0, {"old": 1})
    st.ads_cache[("shop", "tt", "30")] = (1.0, {"old": 1})
    st.ads_cache[("engines", "other")] = (1.0, {"keep": 1})
    st.ingest("shop", [mk("stripe", "ch_9")])
    assert ("results", "shop") not in st.ads_cache and ("shop", "tt", "30") not in st.ads_cache
    assert ("engines", "other") in st.ads_cache                    # another business is left alone


def test_home_results_follow_the_period_picked(tmp_path):
    from datetime import timedelta
    a = create_app({"shop": {"api_key": "k" * 24, "name": "S", "currency": "AED"}}, str(tmp_path / "p.db"), start_worker=False)
    st = a.extensions["paysignal"]
    now = datetime.now(timezone.utc)
    old = Payment(client_id="shop", source="shopify", external_id="1", kind="purchase", amount=500.0, currency="AED",
                  occurred_at=now - timedelta(days=20), email="o@b.com", ttclid="E.C.old")
    new = Payment(client_id="shop", source="shopify", external_id="2", kind="purchase", amount=965.0, currency="AED",
                  occurred_at=now - timedelta(hours=3), email="n@b.com", ttclid="E.C.new")
    st.ingest("shop", [old, new])
    c = a.test_client()
    H = {"X-API-Key": "k" * 24}
    week = c.get("/proads-results/shop?period=7", headers=H).json
    month = c.get("/proads-results/shop?period=30", headers=H).json
    assert week["orders"] == 1 and week["money"] == 965.0
    assert month["orders"] == 2 and month["money"] == 1465.0
    assert week["window"]["period"] == "7" and week["window"]["start"] < week["window"]["end"]
    assert c.get("/proads-results/shop", headers=H).json["window"]["period"] == "all"


def test_exact_shopify_numbers_for_the_circles(tmp_path):
    from datetime import timedelta
    a = create_app({"shop": {"api_key": "k" * 24, "name": "S", "currency": "AED"}}, str(tmp_path / "s.db"), start_worker=False)
    st = a.extensions["paysignal"]
    now = datetime.now(timezone.utc)
    mkp = lambda src, ext, amt, mins, **kw: Payment(client_id="shop", source=src, external_id=ext, kind="purchase", amount=amt, currency="AED",
                                                    occurred_at=now - timedelta(minutes=mins), **({"email": f"{ext}@b.com"} | kw))
    c = a.test_client()
    H = {"X-API-Key": "k" * 24}
    assert c.get("/proads-results/shop?period=30", headers=H).json["shopify"]["known"] is False      # no Shopify orders yet
    st.ingest("shop", [mkp("stripe", "ch_1", 965.0, 200, email=None)])                                 # arrives first
    st.ingest("shop", [Payment(client_id="shop", source="shopify", external_id="5001", kind="purchase", amount=965.0, currency="AED",
                               occurred_at=now - timedelta(minutes=200), email="x@b.com", ttclid="E.C.z")])   # same sale, kept as the Stripe copy
    st.ingest("shop", [mkp("shopify", "5002", 400.0, 600, utm_source="instagram", utm_medium="paid")])
    st.ingest("shop", [mkp("shopify", "5003", 300.0, 900)])                                            # fully refunded below
    st.ingest("shop", [Payment(client_id="shop", source="shopify", external_id="refund:1", kind="refund", amount=300.0, currency="AED",
                               occurred_at=now - timedelta(minutes=800), refund_of="5003")])
    st.ingest("shop", [mkp("stripe", "ch_9", 111.0, 100)])                                             # a Stripe-only sale is not Shopify's
    for i, mins in enumerate((50, 70, 90)):
        st.store.db.execute("INSERT INTO checkouts (client_id, checkout_id, created_at, updated_at) VALUES (?,?,?,?)",
                            ("shop", f"c{i}", int((now - timedelta(minutes=mins)).timestamp()), int(now.timestamp())))
    st.store.db.commit()
    sh = c.get("/proads-results/shop?period=7", headers=H).json["shopify"]
    assert sh["known"] and sh["orders"] == 2 and sh["revenue"] == 1365.0, sh        # 965 (as Stripe twin) + 400
    assert sh["from_tiktok"] == 1 and sh["from_meta"] == 1 and sh["checkouts"] == 3
    assert {x["name"]: (x["orders"], x["revenue"]) for x in sh["by_source"]} == {"TikTok ad": (1, 965.0), "Meta ad (Facebook / Instagram)": (1, 400.0)}
