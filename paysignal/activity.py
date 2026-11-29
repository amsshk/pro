"""What ProAds did for a business, as a plain list of dated facts.

Only things ProAds itself recorded are listed (a sale sent, a campaign published, an email sent, a problem it saw at
TikTok). Nothing is estimated: if ProAds is not sure of something, it does not appear."""
from __future__ import annotations

import time
from typing import Optional


class ActivityStore:
    def __init__(self, db):
        self.db = db
        self.db.execute("CREATE TABLE IF NOT EXISTS activity_log (id INTEGER PRIMARY KEY AUTOINCREMENT, client_id TEXT NOT NULL,"
                        " at INTEGER NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '',"
                        " UNIQUE (client_id, kind, ref))")
        self.db.commit()

    def log(self, client_id: str, kind: str, text: str, ref: str = "", at: Optional[int] = None) -> bool:
        """One line per (kind, ref): seeing the same thing again does not repeat it."""
        cur = self.db.execute("INSERT OR IGNORE INTO activity_log (client_id, at, kind, text, ref) VALUES (?,?,?,?,?)",
                              (client_id, int(at or time.time()), kind, text[:300], str(ref)))
        self.db.commit()
        return cur.rowcount == 1

    def recent(self, client_id: str, limit: int = 100) -> list[dict]:
        return [{"at": r[0], "kind": r[1], "text": r[2]} for r in self.db.execute(
            "SELECT at, kind, text FROM activity_log WHERE client_id=? ORDER BY at DESC, id DESC LIMIT ?", (client_id, limit))]


# What each email kind is called when ProAds says it emailed the client.
EMAIL_TEXT = {
    "tt_balance": "TikTok stopped delivering because the ad account balance ran out",
    "tt_learning_on": "a TikTok ad group started learning",
    "tt_learning_off": "an ad group has Skip Learning Phase on",
    "tt_learning_done": "TikTok has enough purchases to finish learning",
    "order": "a new paid order",
    "weekly": "your weekly results",
    "live": "a campaign went live",
    "paused": "a campaign was paused",
    "renews": "your plan renews soon",
    "plan_started": "your plan is active",
    "payment_failed": "a payment failed",
    "plan_ended": "your plan ended",
    "receipt": "your receipt",
    "welcome": "welcome to ProAds",
    "comeback": "a reminder to finish setting up",
    "connected": "a connection is ready",
    "news": "ProAds news",
}
