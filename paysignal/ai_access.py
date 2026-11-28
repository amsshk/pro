"""Keys so a business can connect ChatGPT, Claude or any AI assistant to its own ProAds.

A key belongs to one business, is shown once, is stored only as a hash and can be revoked at any time. It is never the
business's sign-in key. The business chooses when it makes the key: "read" (results, campaigns, recent orders; nothing can
change or spend money) or "full" (also plan and publish campaigns, always paused, and pause or resume them; resuming needs an explicit confirm)."""
from __future__ import annotations

import hashlib
import secrets
import time
from typing import Optional

PREFIX = "pak_"
MAX_ACTIVE = 5

TOOLS = [
    {"name": "proads_overview", "path": "/ai/v1/overview",
     "description": "What ProAds has done for this business since it signed up: campaigns, how many are really active, spend, clicks, "
                    "paid orders from tracked ads, money kept, and sales sent to Meta and TikTok.", "params": {}},
    {"name": "tiktok_campaigns", "path": "/ai/v1/tiktok",
     "description": "TikTok ads for the last 7, 30 or 90 days: spend, views, clicks, payments counted by the TikTok pixel, "
                    "per campaign, plus ProAds' own verified orders for the same days.",
     "params": {"period": {"type": "string", "enum": ["today", "7", "30", "90"], "description": "How many days back (default 30)."}}},
    {"name": "proads_campaigns", "path": "/ai/v1/campaigns",
     "description": "The campaigns ProAds built for this business, on TikTok and Meta: id, name and status.", "params": {}},
    {"name": "shopify_totals", "path": "/ai/v1/shopify",
     "description": "Every Shopify order ProAds holds for this business, from the first to the latest: orders, money kept after refunds, "
                    "per month, per ad source, and how far back ProAds is allowed to read Shopify (history_limit). No customer details.",
     "params": {}},
    {"name": "recent_orders", "path": "/ai/v1/orders",
     "description": "The last 30 paid orders: amount, how it was paid, which ad it came from (or Direct / unknown), "
                    "refunds, and whether it was sent to Meta and TikTok. No customer details.", "params": {}},
]

# Only for keys made with "full access". Each change is recorded in the business's Home activity. Nothing here can touch code,
# settings, billing, messages or customer details, and campaigns are always created paused.
PLATFORMS = ["tiktok", "meta"]
_PC = {"platform": {"type": "string", "enum": PLATFORMS, "description": "tiktok or meta."},
       "campaign_id": {"type": "string", "description": "The campaign id from proads_campaigns."}}
WRITE_TOOLS = [
    {"name": "pause_campaign", "path": "/ai/v1/pause_campaign", "write": True, "required": ["platform", "campaign_id"],
     "description": "Pause one of the campaigns ProAds built (stops spending). Get the id from proads_campaigns.", "params": _PC},
    {"name": "resume_campaign", "path": "/ai/v1/resume_campaign", "write": True, "required": ["platform", "campaign_id", "confirm"],
     "description": "Turn one of the campaigns ProAds built back on. This starts spending the campaign's budget, so "
                    "confirm must be true and the person should have asked for it.",
     "params": {**_PC, "confirm": {"type": "boolean", "description": "Must be true: this spends money."}}},
    {"name": "plan_campaign", "path": "/ai/v1/plan_campaign", "write": True, "required": ["platform", "daily_budget"],
     "description": "Ask ProAds to plan a new ad campaign for this business (audience, ad groups, ad copy). Nothing is created in the "
                    "ad account and nothing is spent. Returns a draft_id for publish_campaign.",
     "params": {"platform": _PC["platform"], "daily_budget": {"type": "number", "description": "Daily budget in the business's ad currency."},
                "goal": {"type": "string", "description": "What the campaign should achieve, in plain words (optional)."},
                "notes": {"type": "string", "description": "Anything ProAds should know, e.g. the product to push (optional)."}}},
    {"name": "publish_campaign", "path": "/ai/v1/publish_campaign", "write": True, "required": ["draft_id"],
     "description": "Create a planned campaign (from plan_campaign) in the business's ad account, using its approved pictures and videos. "
                    "It is always created PAUSED: nothing spends until resume_campaign with confirm.",
     "params": {"draft_id": {"type": "string", "description": "The draft_id returned by plan_campaign."},
                "pixel_id": {"type": "string", "description": "TikTok only: the Pixel number to optimise with (optional; ProAds uses the sales pixel)."},
                "landing_url": {"type": "string", "description": "The shop page the ads open (optional; ProAds uses the business's website)."}}},
]
SCOPES = ("read", "full")

# Only for the ProAds owner's own key: look at any business, read only. Never writes, never reads customer details.
BUSINESS_PARAM = {"business": {"type": "string", "description": "The business id from list_businesses (optional; default is your own)."}}
ADMIN_TOOLS = [{"name": "list_businesses", "path": "/ai/v1/businesses", "params": {},
                "description": "The businesses on ProAds: id, name and website. Use an id as `business` in the read tools."}]


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class AIKeyStore:
    def __init__(self, db):
        self.db = db
        self.db.execute("CREATE TABLE IF NOT EXISTS ai_keys (id INTEGER PRIMARY KEY AUTOINCREMENT, client_id TEXT NOT NULL,"
                        " label TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL,"
                        " last_used INTEGER, revoked INTEGER NOT NULL DEFAULT 0)")
        if "scope" not in [r[1] for r in self.db.execute("PRAGMA table_info(ai_keys)")]:
            self.db.execute("ALTER TABLE ai_keys ADD COLUMN scope TEXT NOT NULL DEFAULT 'read'")      # every older key stays read only
        self.db.commit()

    def create(self, client_id: str, label: str, scope: str = "read") -> Optional[tuple[int, str]]:
        scope = "full" if scope in ("full", "write") else "read"
        if self.db.execute("SELECT COUNT(*) FROM ai_keys WHERE client_id=? AND revoked=0", (client_id,)).fetchone()[0] >= MAX_ACTIVE:
            return None
        key = PREFIX + secrets.token_urlsafe(32)
        cur = self.db.execute("INSERT INTO ai_keys (client_id, label, key_hash, created_at, scope) VALUES (?,?,?,?,?)",
                              (client_id, (label or "My AI").strip()[:40] or "My AI", hash_key(key), int(time.time()), scope))
        self.db.commit()
        return cur.lastrowid, key

    def list(self, client_id: str) -> list[dict]:
        return [{"id": r[0], "label": r[1], "created_at": r[2], "last_used": r[3], "scope": "full" if r[4] in ("full", "write") else "read"} for r in self.db.execute(
            "SELECT id, label, created_at, last_used, scope FROM ai_keys WHERE client_id=? AND revoked=0 ORDER BY id", (client_id,))]

    def revoke(self, client_id: str, key_id: int) -> bool:
        cur = self.db.execute("UPDATE ai_keys SET revoked=1 WHERE client_id=? AND id=? AND revoked=0", (client_id, key_id))
        self.db.commit()
        return cur.rowcount == 1

    def lookup(self, key: str) -> Optional[dict]:
        if not key.startswith(PREFIX):
            return None
        row = self.db.execute("SELECT id, client_id, scope, label FROM ai_keys WHERE key_hash=? AND revoked=0", (hash_key(key),)).fetchone()
        if not row:
            return None
        self.db.execute("UPDATE ai_keys SET last_used=? WHERE id=?", (int(time.time()), row[0]))
        self.db.commit()
        return {"id": row[0], "client_id": row[1], "scope": "full" if row[2] in ("full", "write") else "read", "label": row[3]}

    def client_for(self, key: str) -> Optional[str]:
        k = self.lookup(key)
        return k["client_id"] if k else None


def tools_for(scope: str) -> list[dict]:
    return TOOLS + (WRITE_TOOLS if scope == "full" else [])


def openapi(base: str, write: bool = False) -> dict:
    """The file ChatGPT's Custom GPT 'Actions' imports. Read operations; with write=True also the two campaign actions."""
    paths = {}
    for t in tools_for("full" if write else "read"):
        if t.get("write"):
            props = {k: {"type": v["type"], "description": v["description"], **({"enum": v["enum"]} if "enum" in v else {})} for k, v in t["params"].items()}
            paths[t["path"]] = {"post": {
                "operationId": t["name"], "summary": t["description"], "description": t["description"],
                "requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object", "properties": props, "required": t["required"]}}}},
                "responses": {"200": {"description": "JSON", "content": {"application/json": {"schema": {"type": "object"}}}}}}}
            continue
        paths[t["path"]] = {"get": {
            "operationId": t["name"], "summary": t["description"], "description": t["description"],
            "parameters": [{"name": k, "in": "query", "required": False, "description": v["description"],
                            "schema": {"type": "string", "enum": v["enum"]}} for k, v in t["params"].items()],
            "responses": {"200": {"description": "JSON", "content": {"application/json": {"schema": {"type": "object"}}}}}}}
    return {"openapi": "3.1.0",
            "info": {"title": "ProAds (full access)" if write else "ProAds (read only)", "version": "1.0.0",
                     "description": ("Read this business's ProAds numbers, plan and publish campaigns (always created paused), and pause or resume them. Resuming spends money and needs confirm=true."
                                     if write else "Read this business's ProAds numbers. Cannot change, publish or spend anything.")},
            "servers": [{"url": base}], "paths": paths,
            "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}}, "security": [{"bearer": []}]}


def mcp_tools(scope: str = "read", admin: bool = False) -> list[dict]:
    out = []
    for t in tools_for(scope) + (ADMIN_TOOLS if admin else []):
        props = {}
        if admin and not t.get("write"):
            props.update({k: {"type": v["type"], "description": v["description"]} for k, v in BUSINESS_PARAM.items()})
        for k, v in t["params"].items():
            props[k] = {"type": v.get("type", "string"), "description": v["description"], **({"enum": v["enum"]} if "enum" in v else {})}
        w = bool(t.get("write"))
        out.append({"name": t["name"], "description": t["description"],
                    "inputSchema": {"type": "object", "properties": props, **({"required": t["required"]} if w else {})},
                    "annotations": {"readOnlyHint": not w, "destructiveHint": False}})
    return out
