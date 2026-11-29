import time

import pytest

from paysignal.console import summary
from paysignal.server import create_app

NOW = 1764400000.0
KEY = "admin-test-key-0123456789"


def account(cid, **over):
    base = {"client_id": cid, "facebook": True, "campaigns": 2, "live_campaigns": 1, "orders": 5}
    base.update(over)
    return base


def test_empty_product_reports_off():
    out = summary([], [], {}, {}, now=NOW)
    assert out["product"] == "ProAds"
    assert out["status"] == "off"
    assert out["attention"] == []


def test_contract_shape_is_stable():
    out = summary([], [account("shop")], {}, {"shop": True}, now=NOW)
    assert set(out) == {"product", "generated_at", "status", "headline", "metrics", "attention"}
    for metric in out["metrics"]:
        assert set(metric) == {"key", "label", "value", "unit"}


def test_collected_is_net_of_refunds_and_chargebacks():
    rows = [
        {"kind": "first", "amount": 299.0, "refunded": 0, "chargeback": 0, "currency": "AED"},
        {"kind": "renewal", "amount": 299.0, "refunded": 50.0, "chargeback": 0, "currency": "AED"},
        {"kind": "fee", "amount": 100.0, "refunded": 0, "chargeback": 25.0, "currency": "AED"},
    ]
    out = summary(rows, [account("shop")], {}, {"shop": True}, now=NOW)
    metrics = {m["key"]: m["value"] for m in out["metrics"]}
    assert metrics["collected"] == 623.0
    assert metrics["recurring"] == 249.0
    assert metrics["ad_spend_fees"] == 75.0
    assert metrics["new_subscribers"] == 1


def test_currency_comes_from_the_revenue_rows():
    rows = [{"kind": "first", "amount": 10.0, "currency": "THB"}]
    out = summary(rows, [], {}, {}, now=NOW)
    assert [m["unit"] for m in out["metrics"] if m["key"] == "collected"] == ["THB"]


def test_trial_ending_soon_needs_attention():
    access = {"shop": {"in_trial": True, "trial_started": NOW - 3600, "trial_ends": NOW + 3600, "allowed": True}}
    out = summary([], [account("shop")], access, {"shop": False}, now=NOW)
    assert out["status"] == "attention"
    assert {"label": "Free ad tests ending within 48 hours", "count": 1} in out["attention"]


def test_trial_ending_later_is_not_raised():
    access = {"shop": {"in_trial": True, "trial_started": NOW, "trial_ends": NOW + 10 * 86400, "allowed": True}}
    out = summary([], [account("shop")], access, {"shop": False}, now=NOW)
    assert out["attention"] == []


def test_paying_client_trial_is_never_raised():
    access = {"shop": {"in_trial": True, "trial_started": NOW - 3600, "trial_ends": NOW + 600, "allowed": True}}
    out = summary([], [account("shop")], access, {"shop": True}, now=NOW)
    assert out["attention"] == []


def test_expired_trial_without_a_plan_is_raised():
    access = {"shop": {"in_trial": False, "trial_started": NOW - 10 * 86400, "trial_ends": NOW - 86400, "allowed": False}}
    out = summary([], [account("shop")], access, {"shop": False}, now=NOW)
    assert {"label": "Ad tests ended without a plan", "count": 1} in out["attention"]


def test_never_connected_account_is_raised():
    out = summary([], [account("shop", facebook=False, campaigns=0, live_campaigns=0)], {}, {"shop": False}, now=NOW)
    assert {"label": "Signed up but no ad account connected", "count": 1} in out["attention"]


def test_healthy_product_reports_ok_with_real_numbers():
    rows = [{"kind": "first", "amount": 299.0, "currency": "AED"}]
    out = summary(rows, [account("shop")], {}, {"shop": True}, now=NOW)
    assert out["status"] == "ok"
    assert "1 paying client(s)" in out["headline"]
    assert "299.0" in out["headline"]


# ---- the route ----

@pytest.fixture
def app(tmp_path):
    return create_app({"pro": {"api_key": KEY, "name": "ProAds", "currency": "AED", "admin": True}},
                      str(tmp_path / "t.db"), start_worker=False)


def test_route_requires_an_admin_key(app):
    client = app.test_client()
    assert client.get("/admin/pro/console/summary").status_code in (401, 403)


def test_route_returns_the_contract(app):
    client = app.test_client()
    r = client.get("/admin/pro/console/summary", headers={"X-API-Key": KEY})
    assert r.status_code == 200
    assert r.json["product"] == "ProAds"
    assert set(r.json) == {"product", "generated_at", "status", "headline", "metrics", "attention"}
