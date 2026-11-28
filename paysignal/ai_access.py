"""Read-only keys so a business can connect ChatGPT, Claude or any AI assistant to its own ProAds numbers.

A key belongs to one business, can only READ (results, TikTok campaigns, recent orders), is shown once, is stored only as
a hash, and can be revoked at any time. It is never the business's sign-in key, so pasting it into an AI tool exposes
nothing that can change or spend money."""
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
    {"name": "recent_orders", "path": "/ai/v1/orders",
     "description": "The last 30 paid orders: amount, how it was paid, which ad it came from (or Direct / unknown), "
                    "refunds, and whether it was sent to Meta and TikTok. No customer details.", "params": {}},
]


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class AIKeyStore:
    def __init__(self, db):
        self.db = db
        self.db.execute("CREATE TABLE IF NOT EXISTS ai_keys (id INTEGER PRIMARY KEY AUTOINCREMENT, client_id TEXT NOT NULL,"
                        " label TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL,"
                        " last_used INTEGER, revoked INTEGER NOT NULL DEFAULT 0)")
        self.db.commit()

    def create(self, client_id: str, label: str) -> Optional[tuple[int, str]]:
        if self.db.execute("SELECT COUNT(*) FROM ai_keys WHERE client_id=? AND revoked=0", (client_id,)).fetchone()[0] >= MAX_ACTIVE:
            return None
        key = PREFIX + secrets.token_urlsafe(32)
        cur = self.db.execute("INSERT INTO ai_keys (client_id, label, key_hash, created_at) VALUES (?,?,?,?)",
                              (client_id, (label or "My AI").strip()[:40] or "My AI", hash_key(key), int(time.time())))
        self.db.commit()
        return cur.lastrowid, key

    def list(self, client_id: str) -> list[dict]:
        return [{"id": r[0], "label": r[1], "created_at": r[2], "last_used": r[3]} for r in self.db.execute(
            "SELECT id, label, created_at, last_used FROM ai_keys WHERE client_id=? AND revoked=0 ORDER BY id", (client_id,))]

    def revoke(self, client_id: str, key_id: int) -> bool:
        cur = self.db.execute("UPDATE ai_keys SET revoked=1 WHERE client_id=? AND id=? AND revoked=0", (client_id, key_id))
        self.db.commit()
        return cur.rowcount == 1

    def client_for(self, key: str) -> Optional[str]:
        if not key.startswith(PREFIX):
            return None
        row = self.db.execute("SELECT id, client_id FROM ai_keys WHERE key_hash=? AND revoked=0", (hash_key(key),)).fetchone()
        if not row:
            return None
        self.db.execute("UPDATE ai_keys SET last_used=? WHERE id=?", (int(time.time()), row[0]))
        self.db.commit()
        return row[1]


def openapi(base: str) -> dict:
    """The file ChatGPT's Custom GPT 'Actions' imports. One read-only operation per tool."""
    paths = {}
    for t in TOOLS:
        paths[t["path"]] = {"get": {
            "operationId": t["name"], "summary": t["description"], "description": t["description"],
            "parameters": [{"name": k, "in": "query", "required": False, "description": v["description"],
                            "schema": {"type": "string", "enum": v["enum"]}} for k, v in t["params"].items()],
            "responses": {"200": {"description": "JSON", "content": {"application/json": {"schema": {"type": "object"}}}}}}}
    return {"openapi": "3.1.0",
            "info": {"title": "ProAds (read only)", "version": "1.0.0",
                     "description": "Read this business's ProAds numbers. Cannot change, publish or spend anything."},
            "servers": [{"url": base}], "paths": paths,
            "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}}, "security": [{"bearer": []}]}


def mcp_tools() -> list[dict]:
    out = []
    for t in TOOLS:
        out.append({"name": t["name"], "description": t["description"],
                    "inputSchema": {"type": "object", "properties": {k: {"type": "string", "enum": v["enum"], "description": v["description"]}
                                                                       for k, v in t["params"].items()}},
                    "annotations": {"readOnlyHint": True, "destructiveHint": False}})
    return out
