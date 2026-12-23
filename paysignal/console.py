"""ProAds' answer for the EzDevSoft admin console.

The console reads one summary per product, in one shape, so it can draw any of
them without knowing what the product does. ProAds reports on ProAds and nothing
else; the console does the joining.

Pure functions here, so the shape is tested without a request or a database.
Read only: nothing in this module writes, bills, or calls Meta, TikTok or Stripe.
"""
from __future__ import annotations

import time
from typing import Optional

PRODUCT = "ProAds"
SOON_SECONDS = 48 * 3600


def _net(row: dict) -> float:
    """What was actually kept: collected minus refunds and lost chargebacks."""
    return float(row.get("amount") or 0) - float(row.get("refunded") or 0) - float(row.get("chargeback") or 0)


def _metric(key: str, label: str, value, unit: str = "count") -> dict:
    return {"key": key, "label": label, "value": value, "unit": unit}


def summary(revenue_rows: list[dict], accounts: list[dict], ads_access: dict,
            paying: dict, now: Optional[float] = None) -> dict:
    """Build the console summary.

    revenue_rows  state.revenue.all()
    accounts      state.accounts.overview()
    ads_access    {client_id: billing.ads_access(client_id)}
    paying        {client_id: billing.active(client_id)}
    """
    now = time.time() if now is None else now

    currency = (revenue_rows[0].get("currency") if revenue_rows else None) or "AED"
    firsts = [r for r in revenue_rows if r.get("kind") == "first"]
    renewals = [r for r in revenue_rows if r.get("kind") == "renewal"]
    fees = [r for r in revenue_rows if r.get("kind") == "fee"]
    reversed_amount = sum(float(r.get("refunded") or 0) + float(r.get("chargeback") or 0) for r in revenue_rows)

    paying_clients = sorted(cid for cid, is_paying in paying.items() if is_paying)
    live_campaigns = sum(int(a.get("live_campaigns") or 0) for a in accounts)
    orders_tracked = sum(int(a.get("orders") or 0) for a in accounts)
    never_connected = [
        a for a in accounts
        if not a.get("facebook") and not int(a.get("campaigns") or 0)
    ]

    ending_soon, ended_unpaid = [], []
    for cid, access in ads_access.items():
        if paying.get(cid):
            continue
        ends = access.get("trial_ends")
        if access.get("in_trial") and ends and 0 < (ends - now) <= SOON_SECONDS:
            ending_soon.append(cid)
        elif access.get("trial_started") and not access.get("allowed"):
            ended_unpaid.append(cid)

    attention = []
    if ending_soon:
        attention.append({"label": "Free ad tests ending within 48 hours", "count": len(ending_soon)})
    if ended_unpaid:
        attention.append({"label": "Ad tests ended without a plan", "count": len(ended_unpaid)})
    if never_connected:
        attention.append({"label": "Signed up but no ad account connected", "count": len(never_connected)})
    if reversed_amount:
        attention.append({"label": "Refunded or charged back", "count": round(reversed_amount, 2)})

    collected = round(sum(_net(r) for r in revenue_rows), 2)

    if not accounts and not revenue_rows:
        status, headline = "off", "No businesses registered yet."
    elif attention:
        status = "attention"
        headline = f"{len(paying_clients)} paying client(s), {len(attention)} thing(s) need you."
    else:
        status = "ok"
        headline = f"{len(paying_clients)} paying client(s), {currency} {collected} collected."

    return {
        "product": PRODUCT,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)),
        "status": status,
        "headline": headline,
        "metrics": [
            _metric("paying_clients", "Paying clients", len(paying_clients)),
            _metric("businesses", "Businesses registered", len(accounts)),
            _metric("new_subscribers", "New subscribers (all time)", len(firsts)),
            _metric("collected", "Collected after refunds", collected, currency),
            _metric("recurring", "Of that, renewals", round(sum(_net(r) for r in renewals), 2), currency),
            _metric("ad_spend_fees", "Of that, ad spend fees", round(sum(_net(r) for r in fees), 2), currency),
            _metric("live_campaigns", "Live campaigns", live_campaigns),
            _metric("orders_tracked", "Client orders tracked", orders_tracked),
        ],
        "attention": attention,
    }
