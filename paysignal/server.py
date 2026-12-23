"""ProAds live server.

Receives payment notifications 24/7, checks they are genuine, stores them,
and regularly sends their real value to Meta.

Endpoints (one set per agency client, chosen by <client_id>):
  POST /webhooks/stripe/<client_id>    Stripe sends charge.succeeded / charge.refunded here
  POST /webhooks/shopify/<client_id>   Shopify sends orders/paid / refunds/create here
  POST /upload/csv/<client_id>         offline sales (cash, WhatsApp, POS)      [API key]
  POST /upload/posts/<client_id>       post stats for the organic engine        [API key]
  GET  /report/<client_id>             organic report + totals as JSON          [API key]
  POST /sync/meta/<client_id>          send unsent payments to Meta now         [API key]
  POST /import/<client_id>             day one: Shopify/Stripe/posts history     [API key]
  GET  /audit/<client_id>              first-week audit (?summary=1 for Muse)    [API key]
  POST /ask/<client_id>                ask a question about the results (AI)    [API key]
  POST /campaign/<client_id>           draft a Meta campaign + organic plan (AI)  [API key]
  POST /campaign/<client_id>/publish   create it in Meta Ads Manager, paused       [admin]
  POST /campaign/<client_id>/launch/<campaign_id>  go live / pause             [admin]
  GET  /health

Run locally:   python -m paysignal.server
Production:    gunicorn "paysignal.server:create_app()" --workers 1 --threads 8
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import math
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from typing import Optional
from urllib.parse import urlencode

from flask import Flask, Response, abort, g, jsonify, redirect, request, send_from_directory

from .connectors import parse_csv, parse_shopify_webhook, parse_stripe_event
from .connectors.shopify import verify_hmac
from .connectors.stripe import verify_signature
from .engine import Engine
from . import activity, ai_access, oauth_mcp, ads_watch, affiliates, builder_rules, audience_sync, checklink, console, proads_results, trial_mail, client_mail, audiences, digest, followups, impact, leads, results, export, growth, mailer, news, shopify_app, tiktok, tiktok_api, whatsapp, windsor
from .identity import hash_phone, normalize_phone
from .accounts import AccountStore, Limiter, check_password, hash_password, validate_signup
from .ai import MetaAI
from .attribution import make_promo_code, resolve, tag_link
from .dashboard import PLATFORM_NAMES, build_dashboard, _realized
from .ads_report import build_report
from .assistant import PROADS_PRODUCT, CampaignError, ask, build_campaign, business_context
from . import autopilot, billing, buyers, competitors, engines, forecast, leaks, learning, meta_capi, proads_revenue, purchase_funnel, delivery, scaling, social, stripe_sync, media, signals, ledger, meta_ads, meta_connect, settlement
from .connectors.stripe import verify_signature as stripe_signature_ok
from .audit import audit_summary, audit_text, build_audit
from .importers import xlsx_to_csv, import_auto
from .labeler import label_posts, make_labeler
from .organic import OrganicEngine, load_posts_csv
from .store import PaymentStore
from .models import LineItem, Payment

log = logging.getLogger("paysignal")

_SECRET_IN_TEXT = re.compile(r"((?:access_token|api_key|client_secret|token|key|code|appsecret_proof|password)=)[^&\s'\"]+", re.I)


def redact(text: str) -> str:
    """Tokens that ride in URLs (Graph API ?access_token=, Windsor ?api_key=) never reach logs or error messages."""
    return _SECRET_IN_TEXT.sub(r"\1***", text or "")


class _RedactSecrets(logging.Filter):
    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            return True
        clean = redact(msg)
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            clean += "\n" + redact("".join(__import__("traceback").format_exception(type(exc), exc, exc.__traceback__)))
            record.exc_info = None
            record.exc_text = None
        if clean != msg or "\n" in clean:
            record.msg, record.args = clean, ()
        return True


for _name in ("paysignal", "proads", "werkzeug", "urllib3", "requests"):
    logging.getLogger(_name).addFilter(_RedactSecrets())
RETRAIN_SECONDS = 24 * 3600
WEB_DIR = os.path.join(os.path.dirname(__file__), "web")
MIN_DIR = os.path.join(WEB_DIR, "min")
PROADS_VERSION = "2.0"


def web_page_dir(name: str) -> str:
    """Where to serve a page from: the compact build in web/min when it matches the current source page
    (tools/minify_web.mjs records each source's SHA-256), otherwise the readable source page."""
    try:
        with open(os.path.join(MIN_DIR, "manifest.json"), encoding="utf-8") as f:
            want = json.load(f).get(name)
        with open(os.path.join(WEB_DIR, name), "rb") as f:
            have = hashlib.sha256(f.read()).hexdigest()
        if want and want == have and os.path.isfile(os.path.join(MIN_DIR, name)):
            return MIN_DIR
    except (OSError, ValueError):
        pass
    return WEB_DIR
_DUMMY_HASH = hash_password("not-a-real-password")


def load_clients(path: str | None) -> dict:
    """Client settings live in a JSON file outside git (see clients.example.json),
    or in the PAYSIGNAL_CLIENTS environment variable on a hosted server."""
    raw = (os.environ.get("PAYSIGNAL_CLIENTS") or "").strip()
    source = "the PAYSIGNAL_CLIENTS setting"
    if not raw and path and os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            raw, source = f.read().strip(), path
    if not raw:
        return {}
    # curly quotes sneak in when copying from chat apps or documents
    raw = raw.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    try:
        clients = json.loads(raw)
    except json.JSONDecodeError as e:
        raise SystemExit(
            f"ProAds cannot start: {source} is not valid JSON ({e.msg} at character {e.pos}). "
            'It must start with { and look like: {"client-id": {"api_key": "...", "currency": "AED"}}. '
            "Check that it is the whole JSON, not only the key, and that quotes are straight quotes.") from None
    if not isinstance(clients, dict) or not all(isinstance(v, dict) for v in clients.values()):
        raise SystemExit(f'ProAds cannot start: {source} must be {{"client-id": {{...settings...}}}}.')
    for cid, cfg in clients.items():
        if not cfg.get("api_key") or len(str(cfg["api_key"])) < 20 or "REPLACE" in str(cfg["api_key"]).upper() \
                or "PUT-YOUR-KEY" in str(cfg["api_key"]).upper():
            log.warning("client %s has a missing, short or placeholder api_key: set a long random key", cid)
    return clients


class App:
    def __init__(self, clients: dict, db_path: str):
        self.clients = clients
        self.store = PaymentStore(db_path)
        self.lock = threading.RLock()         # one writer at a time; re-entrant so helpers can be called with it held
        self.engines: dict[str, Engine] = {}
        self.posts: dict[str, list] = {}
        self.trained_at: dict[str, float] = {}
        self.ai: MetaAI | None = None          # set in tests; otherwise built from MODEL_API_KEY
        self._shopify_http = None              # set in tests; otherwise a requests session
        self._imports: dict[str, threading.Thread] = {}
        self.accounts = AccountStore(self.store.db)
        self.login_limiter = Limiter()                       # 5 wrong tries -> 15 min lock
        self.signup_limiter = Limiter(max_failures=10, window=3600)
        self.growth_http = None                # set in tests
        self.growth_sent: list | None = None   # set in tests to capture sent events
        self.wa_http = None                    # set in tests
        self.wa_sync = False                   # tests: send WhatsApp events inline
        self.launches = meta_ads.LaunchStore(self.store.db)
        self.drafts = meta_ads.DraftStore(self.store.db)
        self.learnings = learning.LearningStore(self.store.db, os.environ.get("PROADS_SECRET_KEY", "proads"))
        self.ads_http = None                   # set in tests
        self._ig_cache: dict = {}
        self.meta_conns = meta_connect.ConnectionStore(self.store.db)
        self.meta_http = None                  # set in tests
        self.billing = billing.BillingStore(self.store.db)
        self.ledger = ledger.SpendLedger(self.store.db)
        self.fees = settlement.FeePeriods(self.store.db)
        self.economics = engines.EconomicsStore(self.store.db)
        self.unpaid = leaks.UnpaidStore(self.store.db)
        self.signals = signals.SignalLog(self.store.db)
        self.experiments = buyers.ExperimentStore(self.store.db)
        self.revenue = proads_revenue.RevenueStore(self.store.db)
        self.funnel = purchase_funnel.FunnelStore(self.store.db)
        self.delivery = delivery.DeliveryLog(self.store.db)
        self.scaling = scaling.ScalingStore(self.store.db)
        self.social = social.SocialStore(self.store.db)
        self.social_http = None                    # requests, unless a test swaps it
        self.stripe_links = stripe_sync.StripeLinks(self.store.db)
        self.tiktok = tiktok.TikTokStore(self.store.db)
        self.tiktok_http = None                # set in tests
        self.windsor = windsor.WindsorStore(self.store.db)
        self.windsor_http = None               # set in tests
        self.tiktok_ads = tiktok_api.TikTokAdsStore(self.store.db)
        self.news = news.NewsStore(self.store.db)
        self.conquest = competitors.ConquestStore(self.store.db)
        self.partners = affiliates.PartnerStore(self.store.db)
        self.leads = leads.LeadStore(self.store.db)
        self.audience_sync = audience_sync.AudienceSyncStore(self.store.db)
        self.competitor_suggestions = competitors.SuggestionStore(self.store.db)
        self.followups = followups.FollowupStore(self.store.db, shopify_app.encrypt, shopify_app.decrypt)
        self.digests = digest.DigestStore(self.store.db)
        self.results = results.ResultStore(self.store.db)
        self.check_links = checklink.CheckLinkStore(self.store.db)
        self.trial_mails = trial_mail.TrialMailStore(self.store.db)
        self.client_mails = client_mail.ClientMailStore(self.store.db)
        self.ai_keys = ai_access.AIKeyStore(self.store.db)
        self.oauth = oauth_mcp.OAuthStore(self.store.db)
        self.activity = activity.ActivityStore(self.store.db)
        self.store.db.execute("CREATE TABLE IF NOT EXISTS meta_pixel_links (client_id TEXT PRIMARY KEY, pixel_id TEXT NOT NULL,"
                              " name TEXT, token_enc TEXT NOT NULL, added_at INTEGER NOT NULL)")
        self.store.db.commit()
        self.store.db.execute("CREATE TABLE IF NOT EXISTS merged_payments (client_id TEXT NOT NULL, source TEXT NOT NULL,"
                              " external_id TEXT NOT NULL, kept_source TEXT NOT NULL, kept_id TEXT NOT NULL, at INTEGER NOT NULL,"
                              " PRIMARY KEY (client_id, source, external_id))")
        self.store.db.execute("CREATE TABLE IF NOT EXISTS shopify_hook_secrets (client_id TEXT PRIMARY KEY, secret TEXT NOT NULL,"
                              " added_at INTEGER NOT NULL)")
        self.store.db.commit()
        self.news.seed()
        self.tiktok_api_http = None            # set in tests
        self.tiktok_launches = tiktok_api.TikTokLaunchStore(self.store.db)
        self.stripe_http = None
        self.media = media.MediaStore(self.store.db)
        self.media_http = None
        self.media_resolver = None                 # socket.getaddrinfo, unless a test swaps it
        self._nudged: dict = {}
        self.stripe_http = None                # set in tests
        self.billing_sync = False              # tests: add invoice fees inline
        self.ads_cache: dict = {}              # (client, period) -> (time, report)

    def emit_growth(self, event: dict) -> bool:
        """Send one of ProAds' own events to Meta, recorded so a failure is seen and retried, never lost silently.
        The TikTok version (when PROADS_TIKTOK_PIXEL / _TOKEN are set) goes out alongside it."""
        tt = event.pop("_tiktok", None)
        if tt:
            self.emit_tiktok_growth(tt)
        with self.lock:
            if not self.delivery.queued("proads", event):
                return False                         # already sent or queued: never twice

        def done(result, eid=event["event_id"]):
            with self.lock:
                status = self.delivery.result(eid, result)
            if status != "accepted":
                log.warning("ProAds event %s not accepted by Meta yet (%s)", eid, status)
        growth.send_later(event, self.growth_http, self.growth_sent, on_done=done)
        return True

    def emit_tiktok_growth(self, ev: dict) -> None:
        cfg = tiktok.proads_settings()
        if not (cfg["pixel"] and cfg["token"]):
            return
        with self.lock:
            if self.tiktok.was_sent("proads", cfg["pixel"], ev["event_id"]):
                return

        def run():
            res = tiktok.send([ev], cfg["pixel"], cfg["token"], self.tiktok_http or __import__("requests"), cfg["test_code"] or None)
            if res and res[0]["ok"]:
                with self.lock:
                    self.tiktok.mark_sent("proads", cfg["pixel"], [ev["event_id"]])
            else:
                log.warning("TikTok didn't accept ProAds event %s: %s", ev["event"], res and res[0]["message"])
        if self.tiktok_http is not None:
            run()                                    # tests: synchronous
        else:
            threading.Thread(target=run, daemon=True, name="tiktok-growth").start()

    def known(self, client_id: str) -> bool:
        return client_id in self.clients or self.accounts.get(client_id) is not None

    def config(self, client_id: str) -> dict:
        with self.lock:                      # reads the shared database; background jobs write to it at the same time
            return self._config(client_id)

    def _config(self, client_id: str) -> dict:
        cfg = self.clients.get(client_id)
        if cfg is None:
            acct = self.accounts.get(client_id)
            if acct is None:
                abort(404, "unknown client")
            cfg = {"name": acct["name"], "currency": acct["currency"], "website": acct["website"] or "",
                   "self_serve": True}
        if not cfg.get("shopify_webhook_secret"):
            row = self.store.db.execute("SELECT secret FROM shopify_hook_secrets WHERE client_id=?", (client_id,)).fetchone()
            if row:
                try:
                    cfg = {**cfg, "shopify_webhook_secret": shopify_app.decrypt(row[0]), "shopify_webhooks_own": True}
                except Exception:
                    log.warning("could not read the Shopify webhook key of %s", client_id)
        if not (cfg.get("meta") or {}).get("access_token"):
            meta = self.connected_meta(client_id)
            if meta:
                cfg = {**cfg, "meta": meta}
        return cfg

    def connected_meta(self, client_id: str) -> Optional[dict]:
        """Conversions API settings from the client's own Facebook connection, if they chose a Pixel."""
        c = self.meta_conns.get(client_id)
        if not c or not c["pixel_id"] or not c["send_sales"] or (c["expires_at"] and c["expires_at"] < time.time()):
            # no Facebook login: a Pixel connected with its own Conversions API token (Events Manager) also works
            row = self.store.db.execute("SELECT pixel_id, token_enc FROM meta_pixel_links WHERE client_id=?", (client_id,)).fetchone()
            if not row:
                return None
            try:
                return {"dataset_id": row[0], "access_token": shopify_app.decrypt(row[1]), "live": True}
            except Exception:
                log.warning("could not read the Pixel token of %s", client_id)
                return None
        try:
            return {"dataset_id": c["pixel_id"], "access_token": meta_connect.decrypt(c["token"]), "live": True}
        except Exception:
            log.warning("could not read the Meta connection of %s", client_id)
            return None

    def ads_settings(self, client_id: str, is_admin: bool) -> Optional[dict]:
        """Where campaigns get published: the client's own connected ad account, or (for the
        ProAds admin without one) the ad account in the server settings."""
        c = self.meta_conns.get(client_id)
        if c and meta_connect.public_view(c)["ready"]:
            def dead(cid=client_id):
                with self.lock:
                    self.meta_conns.mark_expired(cid)
                log.warning("Facebook session for %s was invalidated: marked for reconnect", cid)
            s = {**meta_connect.ads_settings(c, meta_connect.decrypt(c["token"])), "on_token_invalid": dead}
            if not s["instagram_id"]:
                if is_admin and meta_ads.settings()["instagram_id"]:
                    s["instagram_id"] = meta_ads.settings()["instagram_id"]
                else:
                    found = self.instagram_lookup(client_id, s)
                    if found.get("id"):
                        with self.lock:
                            self.meta_conns.set_instagram(client_id, found["id"])
                        s["instagram_id"] = found["id"]
            return s
        if is_admin and not meta_ads.missing():
            s = meta_ads.settings()
            if not s["instagram_id"]:
                s["instagram_id"] = self.instagram_lookup(client_id, s).get("id", "")
            return {**s, "token_invalid_message":
                    "Facebook cancelled the token in Render's PROADS_ADS_TOKEN (a password change or security check). "
                    "Replace it with a System User token from Business Settings, which isn't tied to your password."}
        return None

    def instagram_lookup(self, client_id: str, s: dict, fresh: bool = False) -> dict:
        """Ask Meta which Instagram account goes with this Page / ad account (remembered for 10 minutes)."""
        key = (client_id, s.get("page_id"), s.get("ad_account"))
        hit = self._ig_cache.get(key)
        if hit and not fresh and hit[0] > time.time():
            return hit[1]
        try:
            found = meta_connect.find_instagram(self.ads_http, s["token"], s.get("page_id", ""), s.get("ad_account", ""))
        except Exception as e:                        # never block publishing on this check
            found = {"why": f"couldn't ask Meta ({type(e).__name__})"}
        self._ig_cache[key] = (time.time() + 600, found)
        return found

    def maybe_activate(self, client_id: str) -> None:
        """First data in from a self-serve account: tell Meta a real user started (once)."""
        acct = self.accounts.get(client_id)
        if not acct or acct["activated_at"]:
            return
        with self.lock:
            first = self.accounts.mark_activated(client_id)
        ctx = growth.load_ctx(acct["ads_ctx"])
        if first and ctx:
            self.emit_growth(growth.build_event("StartTrial", acct, ctx, f"activate:{client_id}"))

    def engine(self, client_id: str) -> Engine:
        if client_id not in self.engines:
            cfg = self.config(client_id)
            promo = {k.upper(): tuple(v) for k, v in cfg.get("promo_map", {}).items()}
            promo.update({r["code"]: (r["platform"], r["post_id"]) for r in self.store.promos(client_id)})
            share = self.signals.cost_share(client_id)          # the business's product cost %, when set
            margin = (1 - share) if share is not None else cfg.get("default_margin", 0.4)
            self.engines[client_id] = Engine(client_id, store=self.store, promo_map=promo, default_margin=margin)
        return self.engines[client_id]

    def posts_for(self, client_id: str) -> list:
        if client_id not in self.posts:
            self.posts[client_id] = self.store.load_posts(client_id)
        return self.posts[client_id]

    def save_posts(self, client_id: str, posts: list) -> None:
        """Merge by post id and keep in the database, so posts survive restarts."""
        merged = {p.post_id: p for p in self.posts_for(client_id)}
        merged.update({p.post_id: p for p in posts})
        self.store.save_posts(client_id, posts)
        self.posts[client_id] = sorted(merged.values(), key=lambda p: p.posted_at)

    def ensure_trained(self, client_id: str, force: bool = False) -> None:
        if force or time.time() - self.trained_at.get(client_id, 0) > RETRAIN_SECONDS:
            self.engine(client_id).train(datetime.now(timezone.utc))
            self.trained_at[client_id] = time.time()

    def require_key(self, client_id: str) -> None:
        """Accepts the business's access key (server settings) or a sign-in session token."""
        if getattr(g, "ai_client", None) == client_id:
            return                          # a verified read-only AI key: set only by ai_client() below, whose routes call just three read views
        cfg = self.config(client_id)
        given = request.headers.get("X-API-Key", "")
        expected = cfg.get("api_key", "")
        # a valid key or sign-in always works: someone spamming wrong keys can't lock the real owner out
        with self.lock:
            signed_in = bool(given) and self.accounts.session_client(given) == client_id
        if signed_in:
            # an admin viewing a business can only read, plus: build competitor plans, and connect the business's
            # Facebook with the admin's own login (agencies run their clients' ad accounts)
            if request.method not in ("GET", "HEAD", "OPTIONS") and self.accounts.session_viewer(given) and \
                    request.path not in (f"/competitors/{client_id}/scan", f"/competitors/{client_id}/conquest",
                                         f"/meta/connect/{client_id}", f"/meta/{client_id}/select", f"/meta/{client_id}/disconnect",
                                         f"/connect/{client_id}/meta-pixel", f"/connect/{client_id}/meta-pixel/disconnect",
                                         f"/meta/{client_id}/token", f"/audiences/{client_id}/meta-sync",
                                         f"/followups/{client_id}/settings"):
                abort(403, "You're viewing this business as admin, so it's view only. Switch back to your account to make changes.")
            return
        if expected and given and hmac.compare_digest(expected, given):
            return
        lock_key = f"key:{client_id}"
        wait = self.login_limiter.locked_for(lock_key)
        if wait:
            abort(429, f"Too many wrong attempts. Try again in {wait // 60 + 1} minutes.")
        if given:
            self.login_limiter.fail(lock_key)
        abort(401, "bad or missing X-API-Key")

    def ingest(self, client_id: str, payments) -> dict:
        """Store payments. Sales from customers who first chatted from a WhatsApp ad are
        credited to that ad, and (if live) reported to Meta."""
        wa_matches = []
        with self.lock:
            new = 0
            for p in payments:
                if p.client_id != client_id:
                    continue
                if p.kind == "refund" and not self._refund_delta(client_id, p):
                    continue
                if self._same_sale_elsewhere(client_id, p):
                    continue
                match = self._wa_match(client_id, p)
                if p.kind == "purchase" and p.payment_method and self.store.fill_payment_method(p):
                    continue                              # known order, now with how it was paid
                if self.store.add(p):
                    new += 1
                    if match and match.get("ctwa_clid"):
                        wa_matches.append((p, match))
        for p, match in wa_matches:
            self._wa_report(client_id, p, match)
        if new:
            self.drop_ad_caches(client_id)
        if new and getattr(self, "instant_meta", False):
            self.nudge_meta(client_id)
        return {"received": len(payments), "new": new, "duplicates": len(payments) - new}

    # The same sale can reach ProAds twice: a Shopify order paid through the shop's own Stripe arrives as a Shopify
    # order AND a Stripe charge. Keep the first, remember the other as merged, and skip its refunds too, so
    # Meta and TikTok never get one sale twice.
    PAYMENT_SOURCES = ("stripe", "shopify")
    MERGE_WINDOW = 15 * 60

    def drop_ad_caches(self, client_id: str) -> None:
        """Something real changed (a new sale, a campaign paused in TikTok): every screen rebuilds from the same fresh data
        instead of one showing the new number while another still shows the old one."""
        for k in [k for k in list(self.ads_cache) if isinstance(k, tuple) and client_id in k]:
            self.ads_cache.pop(k, None)

    def _same_sale_elsewhere(self, client_id: str, p) -> bool:
        if p.source not in self.PAYMENT_SOURCES:
            return False
        db = self.store.db
        if p.kind == "refund":
            return bool(p.refund_of and db.execute("SELECT 1 FROM merged_payments WHERE client_id=? AND source=? AND external_id=?",
                                                   (client_id, p.source, p.refund_of)).fetchone())
        was = db.execute("SELECT kept_source, kept_id FROM merged_payments WHERE client_id=? AND source=? AND external_id=?",
                         (client_id, p.source, p.external_id)).fetchone()
        if was:
            self.store.fill_from_twin(client_id, was[0], was[1], p)       # also heals sales merged before this fix
            return True
        if db.execute("SELECT 1 FROM payments WHERE client_id=? AND source=? AND external_id=?",
                      (client_id, p.source, p.external_id)).fetchone():
            return False                                  # already stored: the normal duplicate check handles it
        others = [x for x in self.PAYMENT_SOURCES if x != p.source]
        rows = db.execute("SELECT data FROM payments WHERE client_id=? AND kind='purchase' AND source IN (%s) AND currency=?"
                          " AND ABS(amount - ?) < 0.01" % ",".join("?" * len(others)),
                          (client_id, *others, p.currency, p.amount)).fetchall()
        cands = []
        for (data,) in rows:
            q = self.store._load((data,))
            utc = lambda d: d if d.tzinfo else d.replace(tzinfo=timezone.utc)
            if abs((utc(q.occurred_at) - utc(p.occurred_at)).total_seconds()) > self.MERGE_WINDOW:
                continue
            if db.execute("SELECT 1 FROM merged_payments WHERE client_id=? AND kept_source=? AND kept_id=?",
                          (client_id, q.source, q.external_id)).fetchone():
                continue                                  # that sale already has its twin
            e1, e2 = (p.email or "").strip().lower(), (q.email or "").strip().lower()
            ph1, ph2 = normalize_phone(p.phone), normalize_phone(q.phone)
            if e1 and e2:
                if e1 == e2:
                    cands.append((0, q))
            elif ph1 and ph2:
                if ph1 == ph2:
                    cands.append((0, q))
            else:
                cands.append((1, q))                      # no contact to compare: only if it's the only possibility
        sure = [q for k, q in cands if k == 0]
        twin = sure[0] if sure else (cands[0][1] if len(cands) == 1 else None)
        if not twin:
            return False
        db.execute("INSERT OR IGNORE INTO merged_payments VALUES (?,?,?,?,?,?)",
                   (client_id, p.source, p.external_id, twin.source, twin.external_id, int(time.time())))
        db.commit()
        self.store.fill_from_twin(client_id, twin.source, twin.external_id, p)
        self.activity.log(client_id, "merge", f"Counted one sale once: {p.source.title()} and {twin.source.title()} both reported {p.amount:,.0f} {p.currency}, "
                          "so your ads were not told about it twice.", f"{p.source}:{p.external_id}")
        log.info("%s: %s order %s is the same sale as %s %s; kept once", client_id, p.source, p.external_id, twin.source, twin.external_id)
        return True

    def _refund_delta(self, client_id: str, p) -> bool:
        """Stripe reports the running total refunded on a charge ("<charge>:refund:<total>"). Record only the part
        not recorded yet, and never refund more than the sale. False = nothing new to record."""
        if not p.refund_of:
            return True
        db = self.store.db
        if db.execute("SELECT 1 FROM payments WHERE client_id=? AND source=? AND external_id=?",
                      (client_id, p.source, p.external_id)).fetchone():
            return False
        if ":refund:" in p.external_id:
            try:
                total = int(p.external_id.rsplit(":refund:", 1)[1])
            except ValueError:
                total = 0
            prev = 0
            for (eid,) in db.execute("SELECT external_id FROM payments WHERE client_id=? AND kind='refund' AND refund_of=?"
                                     " AND external_id LIKE ?", (client_id, p.refund_of, p.refund_of + ":refund:%")):
                try:
                    prev = max(prev, int(eid.rsplit(":refund:", 1)[1]))
                except ValueError:
                    pass
            if total <= prev:
                return False
            if total:
                p.amount = round(p.amount * (total - prev) / total, 2)
        sale = db.execute("SELECT amount FROM payments WHERE client_id=? AND kind='purchase' AND external_id=?",
                          (client_id, p.refund_of)).fetchone()
        if sale:
            room = round(sale[0] - self.store.refunded_amount(client_id, p.refund_of), 2)
            p.amount = min(p.amount, max(0.0, room))
        return p.amount > 0

    def nudge_meta(self, client_id: str) -> None:
        """Send new sales to Meta now instead of waiting for the 10-minute cycle (at most every 20 seconds)."""
        now = time.time()
        if now - self._nudged.get(client_id, 0) < 20:
            return
        self._nudged[client_id] = now

        def run():
            try:
                self.sync_meta(client_id)
            except Exception:
                log.exception("instant meta send failed for %s", client_id)
            try:                                          # TikTok too: a sale reaches both within seconds, not minutes
                if getattr(self, "tiktok_push", None) and self.tiktok.get(client_id):
                    self.tiktok_push(client_id)
            except Exception:
                log.exception("instant TikTok send failed for %s", client_id)
        threading.Thread(target=run, daemon=True, name="meta-now").start()

    # ----- WhatsApp -----
    def waba_client(self, waba_id: str) -> Optional[str]:
        for cid, cfg in self.clients.items():
            if str((cfg.get("whatsapp") or {}).get("waba_id") or "") == waba_id and waba_id:
                return cid
        return None

    def _wa_match(self, client_id: str, p) -> Optional[dict]:
        """If this purchase's phone belongs to a chat that came from an ad, credit the ad."""
        if p.kind != "purchase" or not p.phone:
            return None
        ph = hash_phone(p.phone)
        match = whatsapp.attribution_for(self.store.chat_for(client_id, ph) if ph else None, p.occurred_at)
        if match and not (p.utm_content or p.utm_source or p.promo_code):
            p.utm_source, p.utm_medium, p.utm_content = match["utm_source"], match["utm_medium"], match["utm_content"]
        return match

    def _wa_report(self, client_id: str, p, match: dict) -> None:
        cfg = (self.clients.get(client_id) or {}).get("whatsapp") or {}
        source_id = match["utm_content"].split(":", 1)[1]
        value = round(p.amount, 2)                     # a Purchase is what was paid (or real profit, if chosen)
        if self.signals.value_mode(client_id) == "profit" and self.signals.profit_of(client_id, p) is not None:
            value = round(self.signals.profit_of(client_id, p), 2)
        live = bool(cfg.get("live") and cfg.get("dataset_id") and cfg.get("access_token") and cfg.get("waba_id"))
        status = "too old for Meta (over 7 days)" if whatsapp.too_old_for_meta(p) else ("sending" if live else "practice mode")
        with self.lock:
            first = self.store.log_wa_conversion(client_id, p.external_id, source_id, value, p.currency, status)
        if not first or status != "sending":
            return
        event = whatsapp.purchase_event(p, value, str(cfg["waba_id"]), match["ctwa_clid"])

        def run():
            res = whatsapp.send(event, str(cfg["dataset_id"]), cfg["access_token"], self.wa_http)
            with self.lock:
                self.store.set_wa_conversion(client_id, p.external_id, res["status"])
        if self.wa_sync:
            run()
        else:
            threading.Thread(target=run, daemon=True, name="wa-purchase").start()

    # ----- Shopify app -----
    def shopify_http(self):
        if self._shopify_http is None:
            import requests
            self._shopify_http = requests.Session()
        return self._shopify_http

    def shopify_client(self, client_id: str) -> shopify_app.ShopifyClient:
        """A client with a fresh access token (Shopify access tokens last one hour)."""
        with self.lock:
            shop = self.store.shop_for(client_id)
        if not shop:
            raise shopify_app.ShopifyError("No Shopify store is connected")
        tokens = json.loads(shopify_app.decrypt(shop["tokens"]))
        now = time.time()
        if tokens.get("access_expires") and now >= tokens["access_expires"]:
            if not tokens.get("refresh_token") or (tokens.get("refresh_expires") or 0) <= now:
                raise shopify_app.ShopifyError("Shopify access expired: please connect the store again")
            tokens = shopify_app.refresh_tokens(self.shopify_http(), shop["shop"], tokens["refresh_token"])
            with self.lock:
                self.store.update_shop_tokens(client_id, shopify_app.encrypt(json.dumps(tokens)))
        return shopify_app.ShopifyClient(shop["shop"], tokens["access_token"], self.shopify_http())

    def start_shopify_import(self, client_id: str, register_webhooks: str | None = None) -> None:
        with self.lock:
            running = self._imports.get(client_id)
            if running and running.is_alive():
                return
            self.store.set_sync(client_id, "running", "Importing orders…")
            t = threading.Thread(target=self._shopify_import, args=(client_id, register_webhooks),
                                 daemon=True, name=f"shopify-import-{client_id}")
            self._imports[client_id] = t
        t.start()

    def _shopify_import(self, client_id: str, register_webhooks: str | None) -> None:
        try:
            client = self.shopify_client(client_id)
            problems = client.register_webhooks(register_webhooks) if register_webhooks else []
            costs = self.config(client_id).get("costs", {}) if self.known(client_id) else {}
            orders, batch = 0, []
            for node in client.orders():
                pays = shopify_app.order_to_payments(node, client_id, costs)
                orders += sum(p.kind == "purchase" for p in pays)
                batch += pays
                if len(batch) >= 200:
                    self.ingest(client_id, batch)
                    batch = []
                    with self.lock:
                        self.store.set_sync(client_id, "running", f"Importing orders… {orders} so far")
            if batch:
                self.ingest(client_id, batch)
            with self.lock:
                scope = (self.store.shop_for(client_id) or {}).get("scope") or ""
            notes = [f"{orders} paid orders imported"]
            if "read_all_orders" not in scope:
                notes.append("Shopify allows the last 60 days only")
            if not client.protected:
                notes.append("without customer emails and phones (needs Shopify's approval)")
            if problems:
                notes.append("live updates not fully set up: " + "; ".join(problems)[:200])
            with self.lock:
                self.store.set_sync(client_id, "done", " · ".join(notes), imported=orders)
                self.trained_at.pop(client_id, None)
            if orders:
                self.maybe_activate(client_id)
        except Exception as e:
            log.exception("shopify import failed for %s", client_id)
            with self.lock:
                self.store.set_sync(client_id, "error", str(e)[:300])

    def sync_meta(self, client_id: str) -> dict:
        cfg = self.config(client_id)
        meta = cfg.get("meta", {})
        live = bool(meta.get("live")) and meta.get("dataset_id") and meta.get("access_token")
        with self.lock:
            self.ensure_trained(client_id)
            results = self.engine(client_id).push_to_meta(
                dataset_id=meta.get("dataset_id", ""), access_token=meta.get("access_token", ""),
                dry_run=not live, test_event_code=meta.get("test_event_code"),
                value_mode=meta.get("value_mode") or self.signals.value_mode(client_id),
                profit_of=lambda p: self.signals.profit_of(client_id, p))
        with self.lock:
            self.signals.log(client_id, "live" if live else "practice", results)
        batches = [r for r in results if not r.get("report")]
        sent = sum(r["count"] if r.get("dry_run") else int(r.get("body", {}).get("events_received", 0) or 0)
                   for r in batches)
        errors = [r["body"] for r in batches if not r.get("dry_run") and r.get("status") != 200]
        return {"mode": "live" if live else "dry_run", "batches": len(batches), "events": sent, "errors": errors}


def _admins(state: "App") -> set[str]:
    names = {x.strip() for x in os.environ.get("PROADS_ADMINS", "pro").split(",") if x.strip()}
    return {cid for cid, cfg in state.clients.items() if cfg.get("admin") or cid in names}


def _clear_admin_example_data(state: "App") -> None:
    """Once: remove example sales and posts that were uploaded to the ProAds account itself while testing.
    ProAds' own Home shows sign-ups and clients instead, so these were only ever made-up numbers."""
    db = state.store.db
    db.execute("CREATE TABLE IF NOT EXISTS migrations (name TEXT PRIMARY KEY, done_at TEXT NOT NULL DEFAULT (datetime('now')))")
    if db.execute("SELECT 1 FROM migrations WHERE name='clear_admin_example_data'").fetchone():
        return
    for cid in _admins(state):
        n = db.execute("DELETE FROM payments WHERE client_id=?", (cid,)).rowcount
        m = db.execute("DELETE FROM posts WHERE client_id=?", (cid,)).rowcount
        if n or m:
            log.info("removed %d example sales and %d posts from the %s account", n, m, cid)
    db.execute("INSERT INTO migrations (name) VALUES ('clear_admin_example_data')")
    db.commit()


def create_app(clients: dict | None = None, db_path: str | None = None, start_worker: bool = None) -> Flask:
    clients = clients if clients is not None else load_clients(os.environ.get("PAYSIGNAL_CLIENTS_FILE", "clients.json"))
    db_path = db_path or os.environ.get("PAYSIGNAL_DB", "paysignal.db")
    state = App(clients, db_path)
    flask = Flask(__name__)
    flask.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024
    VIDEO_MAX = 120 * 1024 * 1024

    @flask.before_request
    def _bigger_uploads_for_video():
        if request.path.endswith("/upload-video"):
            request.max_content_length = VIDEO_MAX + 1024
    flask.extensions["paysignal"] = state
    _clear_admin_example_data(state)

    @flask.after_request
    def _security_headers(resp):
        """Every response: no MIME sniffing, no framing, HTTPS-only once the visit is on HTTPS."""
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        if request.is_secure or request.headers.get("X-Forwarded-Proto", "") == "https":
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.path.startswith(("/auth/", "/status/", "/admin/", "/connect/", "/oauth/")):
            resp.headers.setdefault("Cache-Control", "no-store")
        if request.path.startswith("/ai/") and resp.status_code == 401:       # tells an AI app where to sign in
            resp.headers["WWW-Authenticate"] = f'Bearer resource_metadata="{public_base()}/.well-known/oauth-protected-resource"'
        if request.path.startswith(("/.well-known/oauth", "/oauth/register", "/oauth/token", "/ai/")):
            resp.headers["Access-Control-Allow-Origin"] = "*"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, MCP-Protocol-Version, X-ProAds-Key"
            resp.headers["Access-Control-Expose-Headers"] = "WWW-Authenticate"
        return resp

    @flask.get("/health")
    def health():
        return {"ok": True, "version": PROADS_VERSION, "clients": len(state.clients)}

    @flask.post("/webhooks/stripe/<client_id>")
    def stripe_hook(client_id):
        secret = state.config(client_id).get("stripe_webhook_secret")
        body = request.get_data()
        if not secret or not verify_signature(body, request.headers.get("Stripe-Signature", ""), secret):
            log.warning("rejected stripe webhook for %s: bad signature", client_id)
            abort(401, "bad signature")
        try:
            event = json.loads(body)
        except ValueError:
            abort(400, "invalid json")
        return state.ingest(client_id, parse_stripe_event(event, client_id))

    # ---------- Stripe read automatically (restricted key) ----------
    def stripe_http():
        if state.stripe_http is not None:
            return state.stripe_http
        import requests
        return requests

    def stripe_sync_one(client_id: str) -> dict:
        row = state.stripe_links.get(client_id)
        if not row:
            return {"ok": False}
        now = int(time.time())
        since = (row["last_sync"] - stripe_sync.OVERLAP) if row["last_sync"] else now - stripe_sync.HISTORY_DAYS * 86400
        try:
            key = shopify_app.decrypt(row["key_enc"])
            got = stripe_sync.fetch(stripe_http(), key, client_id, since, now)
        except stripe_sync.StripeSyncError as e:
            with state.lock:
                state.stripe_links.result(client_id, False, str(e))
            log.info("stripe sync for %s: %s", client_id, e)
            return {"ok": False, "error": str(e)}
        except Exception as e:
            with state.lock:
                state.stripe_links.result(client_id, False, "Couldn't read Stripe right now. ProAds will try again shortly.")
            log.warning("stripe sync for %s failed: %s", client_id, e)
            return {"ok": False}
        res = state.ingest(client_id, got["payments"])
        msg = ("Imported your most recent 10,000 payments; older ones were skipped." if got["truncated"] else None)
        with state.lock:
            state.stripe_links.result(client_id, True, msg, res["new"], got["truncated"], now)
        if res["new"]:
            state.maybe_activate(client_id)
        return {"ok": True, **res}
    state.stripe_sync_one = stripe_sync_one

    def stripe_sync_all() -> None:
        with state.lock:
            ids = state.stripe_links.all()
        for cid in ids:
            stripe_sync_one(cid)
    state.stripe_sync_all = stripe_sync_all

    @flask.post("/connect/<client_id>/stripe")
    def stripe_connect(client_id):
        """Paste a restricted, read-only Stripe key once; payments then come in by themselves."""
        state.require_key(client_id)
        key = str((request.get_json(silent=True) or {}).get("key") or "").strip()
        try:
            info = stripe_sync.check_key(stripe_http(), key)
        except stripe_sync.StripeSyncError as e:
            abort(400, str(e))
        try:
            enc = shopify_app.encrypt(key)
        except shopify_app.ShopifyError:
            abort(503, "ProAds can't store keys safely yet (PROADS_SECRET_KEY is missing on the server).")
        with state.lock:
            state.stripe_links.save(client_id, enc, info["live"], info["kind"])
        if getattr(state, "billing_sync", False):
            stripe_sync_one(client_id)
        else:
            threading.Thread(target=stripe_sync_one, args=(client_id,), daemon=True).start()
        log.info("stripe key connected for %s (%s)", client_id, "live" if info["live"] else "test")
        return {"ok": True, **stripe_sync.StripeLinks.public(state.stripe_links.get(client_id)),
                "warning": None if info["live"] else "This is a TEST key: only Stripe test payments will come in."}

    # ---------- TikTok: real sales to TikTok's Events API ----------
    def tiktok_http():
        if state.tiktok_http is not None:
            return state.tiktok_http
        import requests
        return requests

    def tiktok_push(client_id: str) -> dict:
        """Send this business's new paid purchases to TikTok, valued and filtered exactly like the Meta side."""
        with state.lock:
            row = state.tiktok.get(client_id)
            if not row:
                return {"skipped": "not connected"}
            state.ensure_trained(client_id)
            eng = state.engine(client_id)
            mode = (state.config(client_id).get("meta") or {}).get("value_mode") or state.signals.value_mode(client_id)

            def value_of(p):
                prof = state.signals.profit_of(client_id, p) if mode == "profit" else None
                return prof if prof is not None else p.amount
            px = row["pixel_code"]
            pl = tiktok.plan(state.store.purchases(client_id), state.tiktok, client_id,
                             lambda p: state.store.refunded_amount(client_id, p.external_id), value_of, pixel_code=px)
            state.tiktok.mark_sent(client_id, px, [tiktok.event_id(p) for p in pl["refunded"]], "refunded",
                                   "refunded before it was sent")
        events = [tiktok.purchase_event(p, v) for p, v in pl["send"]]
        events = [e for e in events if tiktok.has_match_key(e)]
        held = (f" {pl['held']} newer sale(s) wait {pl['hold_hours']} hours first, so quick refunds are caught." if pl["held"] else "")
        if not events:
            with state.lock:
                if row["status"] in ("waiting", "ok", None):    # an error stays visible until a send works
                    state.tiktok.result(client_id, px, True, ("Connected. New sales go to TikTok as they come in." if row["status"] == "waiting"
                                                          else "Up to date.") + held)
            return {"sent": 0, "held": pl["held"]}
        token = shopify_app.decrypt(row["token_enc"])
        d = tiktok.deliver(events, row["pixel_code"], token, tiktok_http(), row["test_code"])
        with state.lock:
            state.tiktok.mark_sent(client_id, px, d["sent"])
            for eid, why in d["rejected"]:
                state.tiktok.mark_sent(client_id, px, [eid], "rejected", (why or "")[:300])
            if d["stopped"]:
                state.tiktok.result(client_id, px, False, tiktok.explain(d["stopped"]), len(d["sent"]))
            else:
                msg = f"Sent {len(d['sent'])} sale(s) to TikTok" + (" as TEST events (Events Manager > Test events)." if row["test_code"] else ".")
                if d["rejected"]:
                    msg += f" TikTok refused {len(d['rejected'])}: {d['rejected'][0][1]}"
                state.tiktok.result(client_id, px, True, msg + held, len(d["sent"]))
        if d["stopped"]:
            log.warning("TikTok stopped sending for %s: %s", client_id, d["stopped"])
        return {"sent": len(d["sent"]), "rejected": len(d["rejected"]), "error": d["stopped"], "held": pl["held"]}
    state.tiktok_push = tiktok_push

    def tiktok_push_all() -> None:
        with state.lock:
            ids = state.tiktok.all()
        for cid in ids:
            try:
                tiktok_push(cid)
            except Exception:
                log.exception("TikTok send failed for %s", cid)
    state.tiktok_push_all = tiktok_push_all

    @flask.post("/connect/<client_id>/tiktok")
    def tiktok_connect(client_id):
        """Pixel ID + Events API access token from TikTok Events Manager; optional test event code."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        pixel = str(body.get("pixel_code") or "").strip().upper()
        token = re.sub(r"\s+", "", str(body.get("access_token") or ""))      # copies often bring spaces or line breaks
        for label in ("accesstoken:", "token:", "access-token:"):
            if token.lower().startswith(label):
                token = token[len(label):]
        test = str(body.get("test_event_code") or "").strip() or None
        if pixel.isdigit():
            abort(400, "That's a TikTok account or Business Center ID (only numbers), not a Pixel ID. The Pixel ID is in TikTok Events Manager, under the Pixel's name, and has letters and numbers (like C4ABC123DEF456).")
        if not tiktok.PIXEL_RE.match(pixel):
            abort(400, "That doesn't look like a TikTok Pixel ID. In TikTok Events Manager, copy the ID shown under the Pixel's name (letters and numbers, like C4ABC123DEF456).")
        if not token:
            abort(400, "The access token box is empty. In TikTok Events Manager: open the Pixel > Settings > Events API > Generate access token, copy it and paste it in the second box.")
        if token.isdigit():
            abort(400, "That's an ID (only numbers), not an access token. Generate the token in TikTok Events Manager: Pixel > Settings > Events API > Generate access token.")
        if token.upper() == pixel:
            abort(400, "That's the Pixel ID again. The second box needs the access token: Pixel > Settings > Events API > Generate access token.")
        if len(token) < 16:
            abort(400, f"That token looks too short ({len(token)} characters). Copy the whole access token from TikTok Events Manager (Pixel > Settings > Events API > Generate access token).")
        try:
            enc = shopify_app.encrypt(token)
        except shopify_app.ShopifyError:
            abort(503, "ProAds can't store keys safely yet (PROADS_SECRET_KEY is missing on the server).")
        with state.lock:
            state.tiktok.save(client_id, pixel, enc, test, str(body.get("name") or "").strip() or None)
        log.info("tiktok connected for %s (%s)", client_id, "test" if test else "live")
        if state.tiktok_http is not None:            # tests: send right away
            res = tiktok_push(client_id)
        else:                                         # never keep the page waiting on TikTok
            def bg():
                try:
                    tiktok_push(client_id)
                except Exception:
                    log.exception("first TikTok send failed for %s", client_id)
                    with state.lock:
                        state.tiktok.result(client_id, pixel, False, "ProAds couldn't send to TikTok yet. It will try again in a few minutes.")
            threading.Thread(target=bg, daemon=True, name="tiktok-first-send").start()
            res = {}
        with state.lock:
            out = state.tiktok.public(client_id)
        if not res and out.get("status") == "waiting":
            out["message"] = "Connected. ProAds is sending your recent sales to TikTok now: refresh in a minute to see the result."
        return {"ok": not res.get("error"), **out}

    @flask.get("/tiktok/<client_id>/link")
    def tiktok_link(client_id):
        """The ad's website URL with TikTok's click tags, so each sale shows the exact campaign and ad."""
        state.require_key(client_id)
        try:
            return {"url": tiktok.tracking_url(request.args.get("url", ""))}
        except ValueError as e:
            abort(400, str(e))

    @flask.get("/tiktok/<client_id>/sales")
    def tiktok_sales(client_id):
        """Verified sales that came from TikTok ads, per campaign and ad (refunds taken off)."""
        state.require_key(client_id)
        days = max(1, min(int(request.args.get("days", "30") or 30), 365))
        since = datetime.now(timezone.utc) - timedelta(days=days)
        with state.lock:
            ps = state.store.purchases(client_id)
            res = tiktok.sales_by_ad(ps, lambda p: state.store.refunded_amount(client_id, p.external_id), since)
        # the paid orders in the same days that carry no TikTok tag: said plainly, so nothing looks missing
        oth = {"meta": 0, "google": 0, "unknown": 0}
        for p_ in ps:
            if p_.occurred_at < since or tiktok.from_tiktok(p_):
                continue
            oth["meta" if proads_results.from_ads(p_) == "meta" else "google" if getattr(p_, "gclid", None) else "unknown"] += 1
        res["others"] = oth
        res["days"] = days
        res["currency"] = state.config(client_id).get("currency") or "AED"
        return res

    # ---------- TikTok spend via Windsor.ai, next to verified sales per ad ----------
    def windsor_http():
        if state.windsor_http is not None:
            return state.windsor_http
        import requests
        return requests

    def windsor_sync(client_id: str, days: int = 7) -> dict:
        with state.lock:
            row = state.windsor.get(client_id)
        if not row:
            return {"skipped": "not connected"}
        frm, to = windsor.window(days)
        try:
            rows = windsor.fetch(windsor_http(), shopify_app.decrypt(row["key_enc"]), frm, to, row["accounts"])
        except windsor.WindsorError as e:
            with state.lock:
                state.windsor.result(client_id, False, str(e))
            return {"error": str(e)}
        with state.lock:
            state.windsor.put(client_id, rows)
            n = state.windsor.db.execute("SELECT COUNT(*) FROM tiktok_spend WHERE client_id=?", (client_id,)).fetchone()[0]
            ads = len({r["ad_id"] for r in rows})
            state.windsor.result(client_id, True, f"Read TikTok spend for {ads} ad(s) from {frm} to {to}." if rows else
                                 "Connected, but Windsor has no TikTok ad spend for these dates. Check the TikTok account is connected in Windsor.", n)
        return {"rows": len(rows)}
    state.windsor_sync = windsor_sync

    def windsor_sync_all() -> None:
        with state.lock:
            ids = state.windsor.all()
        for cid in ids:
            with state.lock:
                row = state.windsor.get(cid)
            if row and row["last_sync"] and time.time() - row["last_sync"] < windsor.SYNC_EVERY:
                continue
            try:
                windsor_sync(cid, 7)                  # recent days get revised by TikTok: re-read a week each time
            except Exception:
                log.exception("Windsor sync failed for %s", cid)
    state.windsor_sync_all = windsor_sync_all

    @flask.post("/connect/<client_id>/windsor")
    def windsor_connect(client_id):
        """Windsor.ai API key (read-only use). Checked against Windsor, then 90 days of TikTok spend are read."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        key = re.sub(r"\s+", "", str(body.get("api_key") or ""))
        accounts = re.sub(r"[^0-9,]", "", str(body.get("accounts") or "")) or None
        if len(key) < 16:
            abort(400, "Paste the Windsor.ai API key (in Windsor.ai: your account page, or the API section of any connector).")
        try:
            frm, to = windsor.window(windsor.HISTORY_DAYS)
            rows = windsor.fetch(windsor_http(), key, frm, to, accounts)
        except windsor.WindsorError as e:
            abort(400, str(e))
        try:
            enc = shopify_app.encrypt(key)
        except shopify_app.ShopifyError:
            abort(503, "ProAds can't store keys safely yet (PROADS_SECRET_KEY is missing on the server).")
        with state.lock:
            state.windsor.save(client_id, enc, accounts)
            state.windsor.put(client_id, rows)
            ads = len({r["ad_id"] for r in rows})
            state.windsor.result(client_id, True, f"Read TikTok spend for {ads} ad(s), last {windsor.HISTORY_DAYS} days." if rows else
                                 "Connected, but Windsor has no TikTok ad spend in the last 90 days. Check the TikTok account is connected in Windsor.", len(rows))
            out = windsor.WindsorStore.public(state.windsor.get(client_id))
        return {"ok": True, **out}

    @flask.post("/connect/<client_id>/windsor/disconnect")
    def windsor_disconnect(client_id):
        state.require_key(client_id)
        with state.lock:
            state.windsor.remove(client_id)
        return {"ok": True, "note": "ProAds deleted the Windsor key and the TikTok spend it had read."}

    # ---------- TikTok Marketing API: connect the ad account, read spend per ad ----------
    def tt_http():
        if state.tiktok_api_http is not None:
            return state.tiktok_api_http
        import requests
        return requests

    def tt_back(result: str, message: str = ""):
        q = urlencode({"tiktok": result, **({"message": message} if message else {})})
        return redirect("/app#/upload?" + q)

    @flask.post("/account/<client_id>/website")
    def account_website(client_id):
        """The shop's own website: where ads send people and what the AI reads about the business."""
        state.require_key(client_id)
        w = str((request.get_json(silent=True) or {}).get("website") or "").strip()
        if w and not re.match(r"^https?://", w):
            w = "https://" + w
        if w and not re.match(r"^https://[a-z0-9.-]+\.[a-z]{2,}(/.*)?$", w, re.I):
            abort(400, "Enter the shop's website, like https://yourshop.com.")
        if re.search(r"(instagram|tiktok|facebook)\.com|wa\.me", w, re.I):
            abort(400, "Use the shop's own website here (where people buy), not a social profile.")
        if state.accounts.get(client_id) is None:
            abort(400, "This business's website is set in the server settings.")
        with state.lock:
            state.accounts.set_website(client_id, w)
        return {"ok": True, "website": w}

    @flask.post("/tiktok/connect/<client_id>")
    def tiktok_ads_connect(client_id):
        """Returns TikTok's approval page. Only works in the browser that asked (see bound())."""
        state.require_key(client_id)
        if not tiktok_api.available():
            abort(503, "Connecting TikTok ad accounts isn't switched on yet (TIKTOK_APP_ID and TIKTOK_APP_SECRET).")
        nonce = secrets.token_urlsafe(24)
        with state.lock:
            state.store.put_oauth_state(nonce, client_id, "tiktok", time.time())
        return bound({"url": tiktok_api.authorize_url(nonce, public_url() + "/tiktok/callback")}, nonce)

    @flask.get("/tiktok/callback")
    def tiktok_ads_callback():
        st_arg = request.args.get("state", "")
        code = request.args.get("auth_code") or request.args.get("code") or ""
        if not code:
            return tt_back("error", "TikTok connection was cancelled.")
        if not same_browser(st_arg):
            return tt_back("error", "Please start connecting TikTok from ProAds, in this same browser.")
        with state.lock:
            found = state.store.pop_oauth_state(st_arg)
        if not found or found[1] != "tiktok" or time.time() - found[2] > tiktok_api.STATE_TTL:
            return tt_back("error", "This connect link expired. Please start again.")
        client_id = found[0]
        if not state.known(client_id) or not tiktok_api.available():
            return tt_back("error", "Unknown ProAds account.")
        try:
            tok = tiktok_api.exchange_code(tt_http(), code)
            advs = tiktok_api.advertisers(tt_http(), tok["access_token"], tok["advertiser_ids"])
        except Exception as e:
            log.warning("tiktok connect failed for %s: %s", client_id, e)
            return tt_back("error", "TikTok did not finish the connection. Please try again.")
        if not advs:
            return tt_back("error", "No TikTok ad account was shared. Connect again and tick your ad account.")
        with state.lock:
            state.tiktok_ads.save(client_id, shopify_app.encrypt(tok["access_token"]),
                                  shopify_app.encrypt(tok["refresh_token"]) if tok["refresh_token"] else "", tok["expires_at"], advs)
        log.info("%s connected TikTok (%d ad accounts)", client_id, len(advs))
        if len(advs) == 1:
            threading.Thread(target=lambda: tiktok_ads_sync(client_id, 90), daemon=True).start() \
                if state.tiktok_api_http is None else tiktok_ads_sync(client_id, 90)
        mail_bg(client_id, "connected", {"platform": "TikTok"})
        admin_note("TikTok connected: " + str(client_id), [f"Account: {client_id}"])
        return tt_back("connected")

    def tt_token(client_id: str, row: dict) -> str:
        """The access token, renewed first if TikTok gave one that expires soon."""
        if row["refresh_enc"] and row["expires_at"] and row["expires_at"] - time.time() < 3600:
            t = tiktok_api.refresh(tt_http(), shopify_app.decrypt(row["refresh_enc"]))
            with state.lock:
                state.tiktok_ads.tokens(client_id, shopify_app.encrypt(t["access_token"]),
                                        shopify_app.encrypt(t["refresh_token"]) if t["refresh_token"] else None, t["expires_at"])
            return t["access_token"]
        return shopify_app.decrypt(row["token_enc"])

    def tiktok_ads_sync(client_id: str, days: int = 7) -> dict:
        with state.lock:
            row = state.tiktok_ads.get(client_id)
        if not row or not row["advertiser_id"]:
            return {"skipped": "no ad account chosen"}
        frm, to = windsor.window(days)
        try:
            token = tt_token(client_id, row)
            rows = tiktok_api.report(tt_http(), token, row["advertiser_id"], frm, to)
        except tiktok_api.TikTokAPIError as e:
            expired = e.code in tiktok_api.TOKEN_CODES
            with state.lock:
                state.tiktok_ads.result(client_id, "expired" if expired else "error",
                                        "TikTok ended ProAds' access. Connect the TikTok ad account again." if expired else str(e))
            return {"error": str(e)}
        except Exception as e:
            with state.lock:
                state.tiktok_ads.result(client_id, "error", f"Couldn't reach TikTok ({type(e).__name__}). ProAds will try again.")
            return {"error": type(e).__name__}
        for r in rows:
            r.update({"account_id": row["advertiser_id"], "currency": row["currency"] or ""})
        with state.lock:
            state.windsor.put(client_id, rows)
            ads = len({r["ad_id"] for r in rows})
            state.tiktok_ads.result(client_id, "ok", f"Read spend for {ads} ad(s) from {frm} to {to}." if rows else
                                    f"Connected. No ad spend between {frm} and {to}.")
        return {"rows": len(rows)}
    state.tiktok_ads_sync = tiktok_ads_sync

    def tiktok_ads_sync_all() -> None:
        with state.lock:
            ids = state.tiktok_ads.all()
        for cid in ids:
            with state.lock:
                row = state.tiktok_ads.get(cid)
            if row and row["last_sync"] and time.time() - row["last_sync"] < 3600:
                continue
            try:
                tiktok_ads_sync(cid, 7)
            except Exception:
                log.exception("TikTok sync failed for %s", cid)
    state.tiktok_ads_sync_all = tiktok_ads_sync_all

    @flask.post("/tiktok/<client_id>/advertiser")
    def tiktok_ads_choose(client_id):
        state.require_key(client_id)
        adv = str((request.get_json(silent=True) or {}).get("advertiser_id") or "")
        with state.lock:
            if not state.tiktok_ads.choose(client_id, adv):
                abort(400, "Pick one of the ad accounts you shared with ProAds.")
        res = tiktok_ads_sync(client_id, 90)
        with state.lock:
            return {"ok": not res.get("error"), **tiktok_api.TikTokAdsStore.public(state.tiktok_ads.get(client_id))}

    @flask.post("/tiktok/<client_id>/sync")
    def tiktok_ads_sync_now(client_id):
        """Read the last 90 days again now."""
        state.require_key(client_id)
        res = tiktok_ads_sync(client_id, 90)
        with state.lock:
            return {"ok": not res.get("error"), **tiktok_api.TikTokAdsStore.public(state.tiktok_ads.get(client_id))}

    @flask.post("/tiktok/<client_id>/disconnect")
    def tiktok_ads_disconnect(client_id):
        state.require_key(client_id)
        with state.lock:
            state.tiktok_ads.remove(client_id)
        return {"ok": True, "note": "ProAds deleted its TikTok access. You can also remove ProAds in TikTok: Settings > Authorizations."}

    @flask.get("/tiktok/<client_id>/results")
    def tiktok_results(client_id):
        """Per TikTok ad: spend (Windsor) next to verified paid orders and money kept (ProAds), with a verdict."""
        state.require_key(client_id)
        return tiktok_results_data(client_id, max(1, min(int(request.args.get("days", "30") or 30), 365)))

    def tiktok_results_data(client_id: str, days: int) -> dict:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        cur = (state.config(client_id).get("currency") or "AED").upper()
        with state.lock:
            spend = state.windsor.spend_by_ad(client_id, since.date().isoformat())
            sales = tiktok.sales_by_ad(state.store.purchases(client_id),
                                       lambda p: state.store.refunded_amount(client_id, p.external_id), since)
            link = windsor.WindsorStore.public(state.windsor.get(client_id))
        econ = economics_for(client_id)
        with state.lock:                               # no sales reaching ProAds = no verdicts (0 orders would look like losing)
            has_sales = any(p.occurred_at >= since for p in state.store.purchases(client_id))
        if not has_sales:
            econ = None
        by_ad = {a["ad_id"]: a for a in sales["ads"] if a["ad_id"]}
        rates: dict = {}
        ads, campaigns = [], {}
        for s_ in spend:
            src = (s_["currency"] or cur).upper()
            if src not in rates:
                try:
                    rates[src] = billing.fx_rate(src, cur)
                except Exception:
                    rates[src] = None
            rate = rates[src]
            sp = round(s_["spend"] * rate, 2) if rate else None
            got = by_ad.pop(s_["ad_id"], None) or {}
            orders = int(got.get("orders", 0))
            kept_orders = orders - int(got.get("refunded_orders", 0))
            kept = float(got.get("kept", 0.0))
            item = {"ad_id": s_["ad_id"], "ad_name": s_["ad_name"], "campaign": s_["campaign"], "ad_group": s_["ad_group"],
                    "spend": sp, "impressions": s_["impressions"], "clicks": s_["clicks"], "orders": orders,
                    "kept_orders": kept_orders, "kept": round(kept, 2),
                    "cost_per_order": round(sp / kept_orders, 2) if sp and kept_orders else None,
                    "return": round(kept / sp, 2) if sp else None}
            if econ and sp is not None and sp > 0:
                item["verdict"] = engines.verdict(sp, kept_orders, econ["target_cpa"], econ["break_even_cpa"])
            ads.append(item)
            c = campaigns.setdefault(s_["campaign_id"] or s_["campaign"], {"campaign": s_["campaign"], "spend": 0.0, "kept_orders": 0, "kept": 0.0})
            c["spend"] += sp or 0
            c["kept_orders"] += kept_orders
            c["kept"] += kept
        for c in campaigns.values():
            c["spend"], c["kept"] = round(c["spend"], 2), round(c["kept"], 2)
            c["promote"] = c["campaign"].lower().startswith("promote_")
        ads.sort(key=lambda a: -(a["spend"] or 0))
        orphan = [a for a in by_ad.values()]                       # tagged sales whose ad had no spend in Windsor
        total_spend = round(sum(a["spend"] or 0 for a in ads), 2)
        return {"days": days, "currency": cur, "windsor": link, "economics": bool(econ), "has_sales": has_sales, "ads": ads,
                "campaigns": sorted(campaigns.values(), key=lambda c: -c["spend"]),
                "total": {"spend": total_spend, "kept_orders": sum(a["kept_orders"] for a in ads),
                          "kept": round(sum(a["kept"] for a in ads), 2),
                          "untagged_orders": sales["total"]["untagged"], "other_orders": sum(a["orders"] for a in orphan)}}

    @flask.post("/connect/<client_id>/tiktok/test")
    def tiktok_test(client_id):
        """One sample Purchase to the active Pixel's Test events (needs the code from TikTok's Test events tab), to
        prove the connection before any real sale. Test events never count in TikTok's reports or learning."""
        state.require_key(client_id)
        code = re.sub(r"\s+", "", str((request.get_json(silent=True) or {}).get("test_event_code") or ""))
        if not code:
            abort(400, "Paste the test code from TikTok Events Manager: open the Pixel > Test events (it looks like TEST12345).")
        with state.lock:
            row = state.tiktok.get(client_id)
        if not row:
            abort(400, "Choose which Pixel receives the sales first.")
        ev = {"event": "Purchase", "event_time": int(time.time()), "event_id": f"proads-test-{secrets.token_hex(4)}",
              "user": tiktok.user_for(email="test@proads.example", external_id=f"proads-test-{client_id}"),
              "properties": {"value": 1.0, "currency": (state.config(client_id).get("currency") or "AED"),
                             "content_type": "product", "order_id": "proads-test"}}
        r = tiktok.send([ev], row["pixel_code"], shopify_app.decrypt(row["token_enc"]), tiktok_http(), code)[0]
        if not r["ok"]:
            abort(400, tiktok.explain(r["message"]))
        return {"ok": True, "message": "Sent. In TikTok Events Manager > " + row["pixel_code"] +
                " > Test events, a Purchase should appear within a minute. Test events don't count in reports or learning."}

    @flask.post("/connect/<client_id>/tiktok/use")
    def tiktok_use(client_id):
        """Switch which saved Pixel receives the sales (the others get nothing, so nothing is counted twice)."""
        state.require_key(client_id)
        pixel = str((request.get_json(silent=True) or {}).get("pixel_code") or "").strip().upper()
        with state.lock:
            if not state.tiktok.activate(client_id, pixel):
                abort(404, "That Pixel isn't saved in this account.")
        threading.Thread(target=lambda: tiktok_push(client_id), daemon=True).start() if state.tiktok_http is None else tiktok_push(client_id)
        with state.lock:
            return {"ok": True, **state.tiktok.public(client_id)}

    @flask.post("/connect/<client_id>/tiktok/disconnect")
    def tiktok_disconnect(client_id):
        """Remove one saved Pixel (pixel_code) or, with none given, all of them."""
        state.require_key(client_id)
        pixel = str((request.get_json(silent=True) or {}).get("pixel_code") or "").strip().upper() or None
        with state.lock:
            state.tiktok.remove(client_id, pixel)
            left = state.tiktok.public(client_id)
        note = "ProAds deleted that Pixel's token. You can also delete the token in TikTok Events Manager."
        if pixel and left["pixels"] and not left["connected"]:
            note += " Choose which of your other Pixels should receive sales."
        return {"ok": True, "note": note, **left}

    @flask.post("/connect/<client_id>/stripe/disconnect")
    def stripe_disconnect(client_id):
        state.require_key(client_id)
        with state.lock:
            state.stripe_links.remove(client_id)
        return {"ok": True, "note": "ProAds deleted the key. To be thorough, also delete it in Stripe (Developers → API keys)."}

    @flask.post("/webhooks/shopify/<client_id>")
    def shopify_hook(client_id):
        cfg = state.config(client_id)
        secret = cfg.get("shopify_webhook_secret")
        body = request.get_data()
        topic0 = request.headers.get("X-Shopify-Topic", "")[:40]
        if not secret or not verify_hmac(body, request.headers.get("X-Shopify-Hmac-Sha256", ""), secret):
            log.warning("rejected shopify webhook for %s: bad hmac", client_id)
            state.check_links.hook(client_id, topic0, False, "no signing key saved" if not secret else "signature didn't match the saved key")
            abort(401, "bad signature")
        state.check_links.hook(client_id, topic0, True)
        try:
            payload = json.loads(body)
        except ValueError:
            abort(400, "invalid json")
        topic = request.headers.get("X-Shopify-Topic", "")
        if topic.startswith("checkouts/"):
            with state.lock:
                return {"checkout": state.followups.checkout(client_id, payload)}
        return state.ingest(client_id, parse_shopify_webhook(topic, payload, client_id, cfg.get("costs", {})))

    @flask.post("/connect/<client_id>/shopify-webhooks")
    def shopify_webhooks_connect(client_id):
        """Free way in when the app can't be installed: the shop owner adds webhooks in Shopify (Settings >
        Notifications > Webhooks) and pastes the signing key Shopify shows there. Stored encrypted."""
        state.require_key(client_id)
        key = re.sub(r"\s+", "", str((request.get_json(silent=True) or {}).get("secret", "")))
        if len(key) < 20 or not re.fullmatch(r"[A-Za-z0-9_\-]+", key):
            abort(400, "Paste the key from Shopify: Settings > Notifications > Webhooks, the line \"Your webhooks will be signed with ...\".")
        with state.lock:
            state.store.db.execute("INSERT INTO shopify_hook_secrets VALUES (?,?,?) ON CONFLICT(client_id) DO UPDATE SET"
                                   " secret=excluded.secret, added_at=excluded.added_at", (client_id, shopify_app.encrypt(key), int(time.time())))
            state.store.db.commit()
        return {"connected": True, "url": f"{public_base()}/webhooks/shopify/{client_id}"}

    @flask.post("/connect/<client_id>/shopify-webhooks/disconnect")
    def shopify_webhooks_disconnect(client_id):
        state.require_key(client_id)
        with state.lock:
            state.store.db.execute("DELETE FROM shopify_hook_secrets WHERE client_id=?", (client_id,))
            state.store.db.commit()
        return {"connected": False}

    @flask.post("/upload/csv/<client_id>")
    def upload_csv(client_id):
        state.require_key(client_id)
        payments, errors = parse_csv(request.get_data(as_text=True), client_id)
        if errors and not payments:
            return jsonify({"errors": errors}), 400
        out = {**state.ingest(client_id, payments), "errors": errors}
        if out["new"]:
            state.maybe_activate(client_id)
        return out

    @flask.post("/upload/posts/<client_id>")
    def upload_posts(client_id):
        state.require_key(client_id)
        posts, errors = load_posts_csv(request.get_data(as_text=True))
        if errors and not posts:
            return jsonify({"errors": errors}), 400
        labels = label_posts(posts, make_labeler())     # Meta AI, Claude, or rules: whichever is set up
        with state.lock:
            state.save_posts(client_id, posts)
        state.maybe_activate(client_id)
        return {"posts": len(posts), "errors": errors, "labels": labels}

    @flask.post("/import/<client_id>")
    def import_history(client_id):
        """Day one: upload a Shopify/Stripe export, a posts export or a sales CSV. Type is detected."""
        state.require_key(client_id)
        cfg = state.config(client_id)
        raw = request.get_data()
        kind = (b"\x89PNG" == raw[:4] and "picture (PNG)") or (raw[:3] == b"\xff\xd8\xff" and "photo (JPG)") or \
            (raw[:4] == b"%PDF" and "PDF") or (raw[4:12] in (b"ftypheic", b"ftypmif1", b"ftypheix") and "photo (HEIC)") or \
            (raw[:4] in (b"GIF8", b"RIFF") and "picture")
        if kind:
            abort(400, f"That's a {kind}, not a spreadsheet. ProAds reads sales from a CSV or Excel file: in Shopify or "
                       "Stripe use Export, or save your sheet as CSV. To show a screenshot to support, send it in chat instead.")
        if raw[:2] == b"PK":                              # an Excel file (.xlsx)
            try:
                text = xlsx_to_csv(raw)
            except Exception:
                abort(400, "This Excel file couldn't be read. Save it as CSV and upload again.")
        else:
            text = raw.decode("utf-8-sig", errors="replace")
        res = import_auto(text, client_id, cfg.get("costs", {}), request.args.get("platform", "instagram"),
                          cfg.get("currency", "AED"))
        if res["kind"] == "unknown":
            return jsonify({"errors": res["errors"]}), 400
        out = {"kind": res["kind"], "errors": res["errors"]}
        if res.get("leads"):
            with state.lock:
                out.update(state.leads.add(client_id, res["leads"]))
            state.maybe_activate(client_id)
            return out
        if res.get("unpaid"):
            with state.lock:
                out["unpaid_kept"] = state.unpaid.add(client_id, res["unpaid"])
        if res["payments"]:
            out.update(state.ingest(client_id, res["payments"]))
            state.trained_at.pop(client_id, None)       # retrain with the new history
        if res["posts"]:
            labels = label_posts(res["posts"], make_labeler())
            with state.lock:
                state.save_posts(client_id, res["posts"])
            out.update(posts=len(res["posts"]), labels=labels)
        if out.get("new") or res["posts"]:
            state.maybe_activate(client_id)
        return out

    @flask.get("/leads/<client_id>")
    def leads_summary(client_id):
        """Messenger and lead-form leads uploaded from Meta Business Suite: buyers per month, ad and team member."""
        state.require_key(client_id)
        with state.lock:
            out = state.leads.summary(client_id)
        out["currency"] = state.config(client_id).get("currency", "AED")
        return out

    @flask.post("/leads/<client_id>/price")
    def leads_price(client_id):
        """Average price of one sale, so buyer counts show as money. Send {"price": null} to remove it."""
        state.require_key(client_id)
        price = (request.get_json(silent=True) or {}).get("price")
        try:
            with state.lock:
                state.leads.set_avg_price(client_id, None if price in (None, "") else float(price))
        except (TypeError, ValueError) as e:
            abort(400, str(e) if isinstance(e, ValueError) and "average" in str(e) else "Enter the average price of one sale, like 1500.")
        return leads_summary(client_id)

    @flask.get("/audit/<client_id>")
    def audit_endpoint(client_id):
        """First-week audit. ?summary=1&language=Arabic adds a Muse-written summary."""
        state.require_key(client_id)
        with state.lock:
            eng = state.engine(client_id)
            audit = build_audit(eng, (state.posts_for(client_id) or None), currency=state.config(client_id).get("currency", "AED"))
            state.trained_at[client_id] = time.time()
            if "error" not in audit:                      # profit only with a real product cost behind it, never a guess
                audit["profit_known"] = state.signals.cost_share(client_id) is not None or any(
                    p.cost_of_goods() is not None for p in eng.store.purchases(client_id))
        if "error" in audit:
            return jsonify(audit), 400
        if not is_admin(client_id):
            with state.lock:
                state.learnings.keep(client_id, audit)       # anonymous ratios only, see learning.py
        out = {"audit": audit, "text": audit_text(audit), "orders_vs_shopify": order_breakdown(client_id)}
        if request.args.get("summary") == "1":
            ai = state.ai or MetaAI()
            if ai.available:
                try:
                    out["summary"] = audit_summary(ai, audit, request.args.get("language", "English"))
                except (PermissionError, RuntimeError) as e:
                    out["summary_error"] = str(e)
            else:
                out["summary_error"] = "AI is not set up: add MODEL_API_KEY from dev.meta.ai"
        return out

    @flask.get("/lessons/<client_id>")
    def lessons_get(client_id):
        state.require_key(client_id)
        with state.lock:
            return {"share": state.learnings.sharing(client_id)}

    @flask.post("/lessons/<client_id>")
    def lessons_set(client_id):
        """Share anonymous lessons or not. Turning it off also deletes what this business contributed."""
        state.require_key(client_id)
        share = (request.get_json(silent=True) or {}).get("share")
        if not isinstance(share, bool):
            abort(400, "send JSON with 'share': true or false")
        with state.lock:
            state.learnings.set_sharing(client_id, share)
        return {"share": share}

    @flask.post("/data/<client_id>/clear-sales")
    def clear_sales(client_id):
        """Remove every imported sale and post (e.g. example files), keeping the account and its connections."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        if body.get("confirm") != "DELETE":
            abort(400, 'send {"confirm": "DELETE"}')
        kept = False
        with state.lock:
            if body.get("keep_lessons"):
                audit = build_audit(state.engine(client_id), (state.posts_for(client_id) or None),
                                    currency=state.config(client_id).get("currency", "AED"))
                kept = state.learnings.keep(client_id + ":archived", audit)
            else:
                state.learnings.forget(client_id)
            n = state.store.db.execute("DELETE FROM payments WHERE client_id=?", (client_id,)).rowcount
            posts = state.store.db.execute("DELETE FROM posts WHERE client_id=?", (client_id,)).rowcount
            state.unpaid.clear(client_id)
            state.leads.clear(client_id)
            state.store.db.commit()
            for cache in (state.engines, state.posts, state.trained_at):
                cache.pop(client_id, None)
        log.info("%s cleared %d sales and %d posts", client_id, n, posts)
        return {"sales_deleted": n, "posts_deleted": posts, "lessons_kept": kept}

    def proads_dashboard(period: str) -> dict:
        """Home for the ProAds account itself: real sign-ups, active companies, paying clients, campaigns."""
        from datetime import date as _date, timedelta as _td
        days = {"today": 1, "7": 7, "30": 30, "90": 90, "365": 365}.get(period, 30)
        end = datetime.now(timezone.utc).date()
        start, prev_start = end - _td(days=days - 1), end - _td(days=2 * days - 1)
        db = state.store.db
        def per_day(sql):
            cur, prev = [0] * days, [0] * days
            for (d,) in db.execute(sql).fetchall():
                if not d:
                    continue
                day = _date.fromisoformat(str(d)[:10])
                if start <= day <= end:
                    cur[(day - start).days] += 1
                elif prev_start <= day < start:
                    prev[(day - prev_start).days] += 1
            return cur, prev
        sign, sign_p = per_day("SELECT created_at FROM accounts")
        act, act_p = per_day("SELECT activated_at FROM accounts")
        camp, camp_p = per_day("SELECT created_at FROM ad_launches")
        paying = sum(1 for r in db.execute("SELECT status FROM billing").fetchall() if r[0] in billing.ACTIVE)
        chg = lambda a, b: round((a - b) / b, 3) if b else None
        m = [("signups", "Sign-ups", sum(sign), sum(sign_p)), ("activated", "Became active", sum(act), sum(act_p)),
             ("campaigns", "Campaigns published", sum(camp), sum(camp_p))]
        newest = [{"name": r[0], "created_at": r[1], "active": bool(r[2])} for r in db.execute(
            "SELECT name, created_at, activated_at FROM accounts ORDER BY created_at DESC LIMIT 6").fetchall()]
        return {"mode": "proads", "period": period, "days": days,
                "dates": [(start + _td(days=i)).isoformat() for i in range(days)],
                "metrics": [{"key": k, "label": l, "value": v, "previous": pv, "change": chg(v, pv)} for k, l, v, pv in m]
                           + [{"key": "paying", "label": "Paying clients", "value": paying, "previous": paying, "change": None}],
                "series": {"signups": {"current": sign, "previous": sign_p}, "activated": {"current": act, "previous": act_p},
                           "campaigns": {"current": camp, "previous": camp_p}},
                "accounts_total": db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0],
                "newest": newest, "campaigns": [{k: l.get(k) for k in ("campaign_id", "name", "status")}
                                                for l in state.launches.list(next(iter(_admins(state)), "pro"))[:5]]}

    @flask.get("/ads/<client_id>")
    def ads_performance(client_id):
        """Live results of the campaigns ProAds published, where they come from, and the truth check."""
        state.require_key(client_id)
        return ads_report_for(client_id, request.args.get("period", "30"), bool(request.args.get("fresh")))

    def ads_report_for(client_id: str, period: str = "30", fresh: bool = False) -> dict:
        days = {"today": 1, "7": 7, "30": 30, "90": 90, "365": 365}.get(period, 30)
        admin = is_admin(client_id)
        sync_launch_status(client_id, force=fresh)
        with state.lock:
            launches = state.launches.list(client_id)
        if not launches:
            return {"has_campaigns": False}
        hit = state.ads_cache.get((client_id, period))
        if hit and time.time() - hit[0] < 600 and not fresh:
            return hit[1]
        s = state.ads_settings(client_id, admin)
        if s is None:
            return {"has_campaigns": True, "error": "Connect Facebook & Instagram again to see live results."}
        kinds = [l.get("conversion") for l in launches if l.get("conversion")]
        kind = "signup" if admin else (max(set(kinds), key=kinds.count) if kinds else "purchase")

        def truth(start, end):
            lo, hi = start.isoformat(), (end + timedelta(days=1)).isoformat()
            with state.lock:
                if kind == "signup" and admin:
                    rows = state.store.db.execute("SELECT ads_ctx, activated_at, client_id FROM accounts WHERE created_at >= ?"
                                                  " AND created_at < ?", (lo, hi)).fetchall()
                    paid = [r for r in rows if "utm_medium=paid" in (r[0] or "")]
                    paying = sum(1 for r in paid if state.billing.active(r[2]))
                    return {"label": "real sign-ups from your ads", "real": len(paid),
                            "active": sum(1 for r in paid if r[1]), "paying": paying, "all_signups": len(rows)}
                eng = state.engine(client_id)
                orders = revenue = refunds = profit = 0.0
                buyers = set()
                for p in eng.store.purchases(client_id):
                    d = p.occurred_at.date()
                    if not (start <= d <= end) or (p.utm_medium or "").lower() != "paid" or \
                            (p.utm_source or "").lower() not in ("meta", "facebook", "instagram", "fb", "ig"):
                        continue
                    ref = eng.store.refunded_amount(client_id, p.external_id)
                    orders += 1; revenue += p.amount; refunds += ref; profit += _realized(eng, p, ref)
                    buyers.add(p.email or p.phone or p.external_id)
                return {"label": "real paying orders from your ads", "real": int(orders), "buyers": len(buyers),
                        "revenue": round(revenue, 2), "refunds": round(refunds, 2), "real_profit": round(profit, 2),
                        "currency": state.config(client_id).get("currency", "AED")}
        try:
            rep = build_report(meta_ads.Publisher(state.ads_http, s), [l["campaign_id"] for l in launches], kind, days,
                               datetime.now(timezone.utc).date(), truth)
        except meta_ads.PublishError as e:
            return {"has_campaigns": True, "error": str(e)}
        rep.update(has_campaigns=True, live=sum(1 for l in launches if l["status"] == "ACTIVE"), campaigns=len(launches),
                   updated_at=int(time.time()))
        state.ads_cache[(client_id, period)] = (time.time(), rep)
        return rep

    PLACEMENT_NAMES = {"PLACEMENT_TIKTOK": "TikTok", "PLACEMENT_PANGLE": "Pangle", "PLACEMENT_GLOBAL_APP_BUNDLE": "Global App Bundle",
                       "PLACEMENT_TOPBUZZ": "TopBuzz", "PLACEMENT_LEMON8": "Lemon8"}

    @flask.get("/ads/<client_id>/tiktok")
    def tiktok_ads_live(client_id):
        """The TikTok ad account, live: spend → views → clicks → what TikTok counts → what was really paid (ProAds)."""
        state.require_key(client_id)
        return tiktok_live_data(client_id, request.args.get("period", "30"), bool(request.args.get("fresh")))

    def tiktok_live_data(client_id: str, period: str = "30", fresh: bool = False) -> dict:
        days_n = {"today": 1, "7": 7, "30": 30, "90": 90, "365": 365}.get(period, 30)
        with state.lock:
            row = state.tiktok_ads.get(client_id)
        if not row or not row["advertiser_id"]:
            return {"connected": False}
        hit = state.ads_cache.get((client_id, "tt", period))
        if hit and time.time() - hit[0] < 180 and not fresh:
            return hit[1]
        today = datetime.now(timezone.utc).date()
        start = today - timedelta(days=days_n - 1)
        try:
            live = tiktok_api.live_summary(tt_http(), tt_token(client_id, row), row["advertiser_id"], start.isoformat(), today.isoformat())
        except tiktok_api.TikTokAPIError as e:
            return {"connected": True, "error": str(e)}
        except Exception as e:
            return {"connected": True, "error": f"Couldn't reach TikTok ({type(e).__name__}). Try again in a minute."}
        dates = [(start + timedelta(days=i)).isoformat() for i in range(days_n)]
        tot = {"spend": 0.0, "impressions": 0, "clicks": 0, "results": 0}
        for d in live["days"].values():
            for k in tot:
                tot[k] += d[k]
        cur = (row["currency"] or state.config(client_id).get("currency", "AED")).upper()
        with state.lock:                                  # ProAds' own truth: verified paid orders in the same days
            eng = state.engine(client_id)
            orders = tracked = 0
            revenue = refunds = 0.0
            for p in eng.store.purchases(client_id):
                if not (start <= p.occurred_at.date() <= today):
                    continue
                ref = eng.store.refunded_amount(client_id, p.external_id)
                if ref >= p.amount - 0.005:
                    continue
                orders += 1
                revenue += p.amount
                refunds += ref
                if p.ttclid or ((p.utm_source or "").lower() == "tiktok" and (p.utm_medium or "").lower() == "paid"):
                    tracked += 1
        out = {"connected": True, "currency": cur, "period": period, "dates": dates,
               "totals": {**{k: (round(v, 2) if k == "spend" else v) for k, v in tot.items()},
                          "ctr": round(tot["clicks"] / tot["impressions"], 4) if tot["impressions"] else 0,
                          "cost_per_result": round(tot["spend"] / tot["results"], 2) if tot["results"] else None},
               "series": {"results": [live["days"].get(d, {}).get("results", 0) for d in dates],
                          "spend": [round(live["days"].get(d, {}).get("spend", 0), 2) for d in dates]},
               "truth": {"orders": orders, "tracked": tracked, "revenue": round(revenue - refunds, 2),
                         "currency": state.config(client_id).get("currency", "AED"),
                         "cost_per_tracked_order": round(tot["spend"] / tracked, 2) if tracked and tot["spend"] else None},
               "countries": live["countries"], "campaigns": live.get("campaigns", []),
               "purchases_known": live.get("purchases_known", True),
               "placements": [{**x, "name": PLACEMENT_NAMES.get(x["name"], x["name"].replace("PLACEMENT_", "").title())} for x in live["placements"]],
               "updated_at": int(time.time())}
        state.ads_cache[(client_id, "tt", period)] = (time.time(), out)
        return out

    # ---------------- Profit engines: Zero-Waste Budget + Ad Autopsy ----------------
    def economics_hints(client_id) -> dict:
        """Numbers ProAds already knows from the sales history, to prefill the form."""
        with state.lock:
            eng = state.engine(client_id)
            audit = build_audit(eng, None, currency=state.config(client_id).get("currency", "AED"))
        if "error" in audit or not audit.get("orders"):
            return {}
        out = {"price": round(audit["gross"] / audit["orders"], 2), "refund_rate": audit.get("refund_rate", 0)}
        cu = audit.get("customers") or {}
        if cu.get("known"):
            out["orders_per_customer"] = round(audit["orders"] / cu["known"], 2)
        return out

    def economics_for(client_id) -> Optional[dict]:
        with state.lock:
            inp = state.economics.get(client_id)
        return engines.economics(inp) if inp else None

    @flask.post("/engines/<client_id>/economics")
    def economics_save(client_id):
        state.require_key(client_id)
        try:
            inp = engines.clean_inputs(request.get_json(silent=True) or {})
        except ValueError as e:
            abort(400, str(e))
        with state.lock:
            state.economics.save(client_id, inp)
        state.ads_cache.pop(("engines", client_id), None)
        return engines.economics(inp)

    @flask.get("/engines/<client_id>")
    def engines_view(client_id):
        """Max affordable cost per customer, each campaign judged against it, and its autopsy."""
        state.require_key(client_id)
        return engines_for(client_id, bool(request.args.get("fresh")))

    def engines_for(client_id: str, fresh: bool = False) -> dict:
        admin = is_admin(client_id)
        econ = economics_for(client_id)
        out = {"economics": econ, "hints": {} if econ else economics_hints(client_id), "campaigns": [],
               "currency": ads_currency(client_id)}
        with state.lock:
            launches = state.launches.list(client_id)
        if not launches:
            return out
        hit = state.ads_cache.get(("engines", client_id))
        if hit and time.time() - hit[0] < 600 and not fresh:
            return {**out, **hit[1]}
        s = state.ads_settings(client_id, admin)
        if s is None:
            return {**out, "error": "Connect Facebook & Instagram again to judge your campaigns."}
        today = datetime.now(timezone.utc).date()
        since = (today - timedelta(days=29)).isoformat()
        pub = meta_ads.Publisher(state.ads_http, s)
        rows = []
        for l in launches:
            kind = "signup" if admin else (l.get("conversion") or "purchase")
            try:
                data = pub.insights([l["campaign_id"]], since, today.isoformat(),
                                    fields="spend,impressions,clicks,inline_link_clicks,frequency,cpm,actions,action_values,account_currency")
            except meta_ads.PublishError as e:
                rows.append({"campaign_id": l["campaign_id"], "name": l.get("name", ""), "error": str(e)[:200]})
                continue
            f = engines.funnel(data[0] if data else {})
            rows.append({"campaign_id": l["campaign_id"], "name": l.get("name", ""), "status": l["status"], "kind": kind,
                         "f": f, "currency": (data[0].get("account_currency") if data else "") or ""})
        # real paying orders from Meta ads (after refunds), to see how much of Meta's count is real money
        meta_total = sum((r["f"]["purchase"] if r.get("kind") == "purchase" else r["f"]["signup"]) for r in rows if "f" in r)
        real = None
        if not admin and meta_total:
            with state.lock:
                eng = state.engine(client_id)
                start = today - timedelta(days=29)
                from_meta = lambda p: (p.utm_medium or "").lower() == "paid" and \
                    (p.utm_source or "").lower() in ("meta", "facebook", "instagram", "fb", "ig")
                purchases = list(eng.store.purchases(client_id))
                # only compare when this business's sales data actually carries ad tracking; otherwise "unknown", not zero
                if any(from_meta(p) for p in purchases):
                    real = sum(1 for p in purchases if start <= p.occurred_at.date() <= today and from_meta(p)
                               and eng.store.refunded_amount(client_id, p.external_id) < p.amount)
        ratio = round(real / meta_total, 2) if real is not None and meta_total else None
        camps = []
        for r in rows:
            if "f" not in r:
                camps.append(r)
                continue
            f, kind = r.pop("f"), r["kind"]
            goal = f["purchase"] if kind == "purchase" else f["signup"]
            item = {**r, "spend": f["spend"], "results": goal, "autopsy": engines.autopsy(f, kind, econ, ratio)}
            if econ and kind == "purchase":
                sales = goal * ratio if ratio is not None else goal
                item["verdict"] = engines.verdict(f["spend"], sales, econ["target_cpa"], econ["break_even_cpa"])
                item["verdict"]["based_on"] = "real paid sales (estimated from your sales data)" if ratio is not None else "Meta's reported purchases"
            camps.append(item)
        result = {"campaigns": camps, "real_ratio": ratio, "period_days": 30, "updated_at": int(time.time())}
        state.ads_cache[("engines", client_id)] = (time.time(), result)
        return {**out, **result}

    @flask.get("/learning/<client_id>")
    def learning_view(client_id):
        """Meta Learning Accelerator: what reached Meta, how well it can be matched, double counting, learning status."""
        state.require_key(client_id)
        admin = is_admin(client_id)
        cfg = state.config(client_id)
        meta = cfg.get("meta", {})
        with state.lock:
            sig = state.signals.summary(client_id)
            last_sale = max((p.occurred_at for p in state.engine(client_id).store.purchases(client_id)), default=None)
            launches = state.launches.list(client_id)
            econ_in = state.economics.get(client_id)
            sent7 = state.signals.sent_purchases_since(client_id, int(time.time()) - 7 * 86400)
        with state.lock:
            mode = state.signals.value_mode(client_id)
            share = state.signals.cost_share(client_id)
            costs_known = share is not None or any(p.cost_of_goods() is not None for p in state.engine(client_id).store.purchases(client_id)[-200:])
        out = {"signals": sig, "pixel": meta.get("dataset_id") or None, "live": bool(meta.get("live")),
               "value_mode": mode, "costs_known": costs_known, "cost_share": None if share is None else round(share * 100, 1),
               "last_sale_at": int(last_sale.timestamp()) if last_sale else None, "admin": admin}
        hit = state.ads_cache.get(("learning", client_id))
        if hit and time.time() - hit[0] < 600 and not request.args.get("fresh"):
            return {**out, **hit[1]}
        s = state.ads_settings(client_id, admin)
        extra = {"double_count": None, "campaigns": []}
        if s:
            version = meta_ads.settings()["version"]
            token = s.get("token")
            if meta.get("dataset_id") and not admin:
                n = signals.pixel_purchases(state.ads_http, token, meta["dataset_id"], version, int(time.time()) - 7 * 86400)
                extra["double_count"] = signals.double_count_check(n, sent7)
            target = engines.economics(econ_in)["target_cpa"] if econ_in else None
            for l in launches:
                kind = "signup" if admin else (l.get("conversion") or "purchase")
                try:
                    r = state.ads_http.get(f"https://graph.facebook.com/{version}/{l['campaign_id']}/adsets",
                                           params={"access_token": token, "limit": 50,
                                                   "fields": "name,effective_status,daily_budget,learning_stage_info"}, timeout=20)
                    body = r.json()
                except Exception as e:
                    extra["campaigns"].append({"campaign_id": l["campaign_id"], "name": l.get("name", ""), "error": str(e)[:150]})
                    continue
                if r.status_code != 200 or "error" in body:
                    extra["campaigns"].append({"campaign_id": l["campaign_id"], "name": l.get("name", ""),
                                               "error": ((body.get("error") or {}).get("message") or "Meta refused")[:150]})
                    continue
                cur = (s.get("currency") or ads_currency(client_id) or "").upper()
                div = 1 if cur in meta_ads.ZERO_DECIMAL else 100
                sets = []
                for a in body.get("data") or []:
                    li = a.get("learning_stage_info") or {}
                    st = (li.get("status") or "").upper()
                    sets.append({"name": a.get("name", ""), "effective_status": a.get("effective_status"),
                                 "daily_budget": float(a.get("daily_budget") or 0) / div,
                                 "learning": {"LEARNING": "learning", "SUCCESS": "learned", "FAIL": "limited"}.get(st, "unknown"),
                                 "conversions_week": li.get("conversions"), "last_edit": li.get("last_sig_edit_ts")})
                extra["campaigns"].append({"campaign_id": l["campaign_id"], "name": l.get("name", ""), "status": l["status"],
                                           "kind": kind, "adsets": sets,
                                           "advice": signals.learning_advice(sets, target, kind)})
        state.ads_cache[("learning", client_id)] = (time.time(), extra)
        return {**out, **extra}

    @flask.post("/learning/<client_id>/settings")
    def learning_settings(client_id):
        """What a Purchase's value means for this business: amount paid (default) or actual profit on the order."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        if "cost_share" in body:                       # "my products cost about 40% of the price"
            raw = body.get("cost_share")
            try:
                pct = None if raw in (None, "") else float(raw)
            except (TypeError, ValueError):
                abort(400, "Enter the cost as a percentage of the price, like 40.")
            if pct is not None and not 1 <= pct <= 95:
                abort(400, "Enter a percentage between 1 and 95.")
            with state.lock:
                state.signals.set_cost_share(client_id, None if pct is None else pct / 100)
                state.engines.pop(client_id, None)       # profit everywhere follows the new product cost
                if pct is None and state.signals.value_mode(client_id) == "profit":
                    state.signals.set_value_mode(client_id, "amount")
        mode = body.get("value_mode")
        if mode is not None:
            if mode not in meta_capi.VALUE_MODES:
                abort(400, "value_mode must be 'amount' or 'profit'")
            with state.lock:
                state.signals.set_value_mode(client_id, mode)
        with state.lock:
            share = state.signals.cost_share(client_id)
            return {"value_mode": state.signals.value_mode(client_id), "cost_share": None if share is None else round(share * 100, 1)}

    # ---------------- Buyer Quality Intelligence ----------------
    def buyer_inputs(client_id):
        with state.lock:
            eng = state.engine(client_id)
            promo = {p["code"].upper(): p["platform"] for p in eng.store.promos(client_id)} if hasattr(eng.store, "promos") else {}
            launches = state.launches.list(client_id)
            names = {meta_ads._slug(l.get("name", ""), 30): l.get("name", "") for l in launches}
            custs, basis, last = buyers.build_customers(eng, promo, names)
        return custs, basis, last, launches

    def refund_delay_days(client_id) -> int:
        """How long refunds take to show up at THIS business (90th percentile), so results aren't trusted too early."""
        with state.lock:
            store = state.engine(client_id).store
            buys = {p.external_id: p.occurred_at for p in store.purchases(client_id)}
            rows = store.db.execute("SELECT data FROM payments WHERE client_id=? AND kind='refund'", (client_id,)).fetchall()
        delays = []
        for (raw,) in rows:
            d = json.loads(raw)
            t0 = buys.get(d.get("refund_of") or "")
            if t0:
                delays.append((datetime.fromisoformat(d["occurred_at"]) - t0).days)
        if len(delays) < 10:
            return 14
        delays.sort()
        return max(7, min(60, delays[int(0.9 * (len(delays) - 1))]))

    def experiment_arms(client_id, e: dict, launches: list, settle_days: int) -> tuple[dict, dict]:
        """Per arm, since the test started: recorded spend and the net value of each real paid purchase.
        'settled' only counts purchases (and spend) old enough for refunds to have arrived."""
        start = datetime.fromtimestamp(e["started_at"], timezone.utc)
        today = datetime.now(timezone.utc).date()
        cutoff = today - timedelta(days=settle_days)
        slug = {l["campaign_id"]: l.get("utm_slug") or meta_ads._slug(l.get("name", ""), 30) for l in launches}
        prelim, settled = {}, {}
        with state.lock:
            eng = state.engine(client_id)
            purchases = eng.store.purchases(client_id)
            for arm, camp in (("control", e["control_campaign"]), ("variant", e["variant_campaign"])):
                spend, _ = state.ledger.total([camp], start.date().isoformat(), today.isoformat())
                spend_s, _ = (state.ledger.total([camp], start.date().isoformat(), cutoff.isoformat())
                              if cutoff >= start.date() else (0.0, ""))
                vals, vals_s = [], []
                for p in purchases:
                    if p.occurred_at < start or (p.utm_medium or "").lower() != "paid" or (p.utm_campaign or "") != slug.get(camp):
                        continue
                    ref = min(eng.store.refunded_amount(client_id, p.external_id), p.amount)
                    v = p.amount - ref - (p.cost_of_goods() or 0.0)        # a fully refunded sale counts as 0, not dropped
                    vals.append(v)
                    if p.occurred_at.date() <= cutoff:
                        vals_s.append(v)
                prelim[arm] = {"campaign_id": camp, "spend": spend, "values": vals}
                settled[arm] = {"campaign_id": camp, "spend": spend_s, "values": vals_s}
        return prelim, settled

    @flask.get("/buyers/<client_id>")
    def buyers_view(client_id):
        """Which real buyers made this business money, what brought them, and what to test next on Meta."""
        state.require_key(client_id)
        custs, basis, last, launches = buyer_inputs(client_id)
        cur = state.config(client_id).get("currency", "AED")
        an = buyers.analyse(custs, last, cur)
        an["value_basis"] = basis
        with state.lock:
            history = state.experiments.list(client_id)
            econ_in = state.economics.get(client_id)
        econ = engines.economics(econ_in) if econ_in else None
        settle_days = refund_delay_days(client_id) if any(e["status"] == "running" for e in history) else 14
        for e in history:
            if e["status"] == "running" and e["started_at"]:
                prelim, settled = experiment_arms(client_id, e, launches, settle_days)
                e["result"] = buyers.evaluate(prelim, settled, (e["design"] or {}).get("min_spend_per_arm"), e["started_at"],
                                              (e["design"] or {}).get("max_days", 14), settle_days)
                with state.lock:
                    state.experiments.save_result(client_id, e["id"], e["result"])
        names = {l["campaign_id"]: l.get("name", "") for l in launches}
        return {"analysis": an, "suggestions": buyers.suggest(an, history, econ, (econ_in or {}).get("daily_budget")),
                "experiments": history, "campaigns": [{"campaign_id": k, "name": v} for k, v in names.items()]}

    @flask.post("/buyers/<client_id>/experiments")
    def experiment_create(client_id):
        """Save a suggested experiment (rebuilt on the server from real data, never taken from the browser)."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        custs, basis, last, _ = buyer_inputs(client_id)
        an = buyers.analyse(custs, last, state.config(client_id).get("currency", "AED"))
        with state.lock:
            history = state.experiments.list(client_id)
            econ_in = state.economics.get(client_id)
        if any(h["dimension"] == body.get("dimension") and h["segment"] == body.get("segment")
               and h["status"] in ("planned", "running") for h in history):
            abort(409, "This test is already planned or running.")
        sug = buyers.suggest(an, history, engines.economics(econ_in) if econ_in else None, (econ_in or {}).get("daily_budget"))
        pick = next((x for x in sug if x["dimension"] == body.get("dimension") and x["segment"] == body.get("segment")), None)
        if not pick:
            abort(404, "That idea isn't supported by your data any more.")
        with state.lock:
            eid = state.experiments.add(client_id, pick)
        return {"id": eid}

    @flask.post("/buyers/<client_id>/experiments/<int:eid>/start")
    def experiment_start(client_id, eid):
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        with state.lock:
            ids = {l["campaign_id"] for l in state.launches.list(client_id)}
            e = state.experiments.get(client_id, eid)
        if not e:
            abort(404, "no such experiment")
        c, v = str(body.get("control_campaign") or ""), str(body.get("variant_campaign") or "")
        if c not in ids or v not in ids or c == v:
            abort(400, "pick two different campaigns published through ProAds: the control and the variant")
        split_id = re.sub(r"\D", "", str(body.get("split_test_id") or ""))[:30]
        s_ = state.ads_settings(client_id, is_admin(client_id))
        if not s_:
            abort(409, "Connect Facebook & Instagram so ProAds can check both campaigns are a fair test.")
        sets = {}
        for camp in (c, v):
            try:
                r = state.ads_http.get(f"https://graph.facebook.com/{meta_ads.settings()['version']}/{camp}/adsets",
                                       params={"access_token": s_["token"], "limit": 50, "fields":
                                               "optimization_goal,promoted_object,attribution_spec,targeting,daily_budget"}, timeout=20)
                body_ = r.json()
            except Exception as ex:
                abort(502, f"Couldn't read campaign {camp} from Meta: {ex}")
            if r.status_code != 200 or "error" in body_:
                abort(502, "Meta: " + ((body_.get("error") or {}).get("message") or "refused"))
            sets[camp] = body_.get("data") or []
        checks = buyers.control_checks(sets[c], sets[v], split_id)
        bad = [x for x in checks if not x["ok"] and not x.get("warning_only")]
        if bad and not body.get("force"):
            resp = jsonify({"error": "Not a fair test yet: " + "; ".join(x["label"].lower() + " fails" for x in bad) + ".",
                            "checks": checks, "can_force": True})
            resp.status_code = 409
            abort(resp)
        with state.lock:
            state.experiments.start(client_id, eid, c, v, checks, split_id)
        return {"started": True, "checks": checks}

    @flask.post("/buyers/<client_id>/experiments/<int:eid>/decide")
    def experiment_decide(client_id, eid):
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        if body.get("decision") not in ("keep", "reject", "inconclusive"):
            abort(400, "decision must be keep, reject or inconclusive")
        with state.lock:
            if not state.experiments.get(client_id, eid):
                abort(404, "no such experiment")
            state.experiments.decide(client_id, eid, body["decision"], str(body.get("note") or ""))
        return {"decided": body["decision"]}

    # ---------------- Autonomous Experiment Engine ----------------
    ACTIVE_EXP = ("proposed", "approved", "running")

    def autopilot_state(client_id):
        """Stages 1-3: opportunities from every engine, three proposals, sizing and the next best experiment."""
        custs, basis, last, launches = buyer_inputs(client_id)
        cur = state.config(client_id).get("currency", "AED")
        an = buyers.analyse(custs, last, cur)
        try:
            eng = engines_for(client_id)
        except Exception as e:
            log.info("autopilot: profit engine skipped: %s", e)
            eng = {}
        try:
            lk = leaks_for(client_id)
        except Exception as e:
            log.info("autopilot: leaks skipped: %s", e)
            lk = {}
        learn = (state.ads_cache.get(("learning", client_id)) or (0, {}))[1]
        with state.lock:
            history = state.experiments.list(client_id)
            econ_in = state.economics.get(client_id)
        hist = [{**h, "kind": h.get("kind") or {"product": "product", "offer": "offer"}.get(h["dimension"], "creative")}
                for h in history]
        ops = autopilot.discover(an, eng, lk, learn, hist)
        econ = engines.economics(econ_in) if econ_in else None
        spent = sum(c.get("spend") or 0 for c in eng.get("campaigns", []) if c.get("results"))
        results = sum(c.get("results") or 0 for c in eng.get("campaigns", []) if c.get("results"))
        cpp = (spent / results) if results >= 5 else ((econ or {}).get("target_cpa") or (econ or {}).get("break_even_cpa"))
        sizing = autopilot.test_budget(cpp, (econ or {}).get("margin_per_sale"), (econ_in or {}).get("daily_budget"))
        if results >= 5:
            sizing["based_on"] = "your real cost per purchase from recent campaigns"
        elif cpp:
            sizing["based_on"] = "your target cost per customer (no campaign history yet)"
        props = autopilot.proposals(ops, sizing)
        return {"opportunities": ops, "proposals": props, "next_best": autopilot.next_best(props), "sizing": sizing,
                "experiments": [h for h in history if h.get("kind")], "launches": launches, "buyers_ready": an.get("ready")}

    @flask.get("/autopilot/<client_id>")
    def autopilot_view(client_id):
        state.require_key(client_id)
        st_ = autopilot_state(client_id)
        settle_days = refund_delay_days(client_id)
        for e in st_["experiments"]:
            if e["status"] == "running" and e["started_at"]:
                prelim, settled = experiment_arms(client_id, e, st_["launches"], settle_days)
                e["result"] = buyers.evaluate(prelim, settled, (e["design"] or {}).get("min_spend_per_arm"), e["started_at"],
                                              14, settle_days)
                # loss guard: settled value the variant lost vs the control's rate, against the agreed limit
                sv = e["result"]["settled"]
                limit = (e["design"] or {}).get("max_acceptable_loss")
                if sv["control"]["spend"] and sv["variant"]["spend"] and limit:
                    lost = (sv["control"]["value"] / sv["control"]["spend"] - sv["variant"]["value"] / sv["variant"]["spend"]) * sv["variant"]["spend"]
                    e["result"]["loss_so_far"] = round(max(0.0, lost), 2)
                    e["result"]["loss_alert"] = lost > limit
                with state.lock:
                    state.experiments.save_result(client_id, e["id"], e["result"])
        st_["campaigns"] = [{"campaign_id": l["campaign_id"], "name": l.get("name", ""), "status": l["status"]}
                            for l in st_.pop("launches") if not l.get("experiment")]
        return st_

    def meta_test_for(client_id) -> autopilot.MetaTest:
        s_ = state.ads_settings(client_id, is_admin(client_id))
        if not s_:
            abort(409, "Connect Facebook & Instagram (with an ad account) first.")
        return autopilot.MetaTest(state.ads_http, s_["token"], s_["ad_account"], meta_ads.settings()["version"])

    def busy_campaigns(client_id) -> set:
        with state.lock:
            return {c for e in state.experiments.list(client_id) if e["status"] in ACTIVE_EXP + ("planned",)
                    for c in (e.get("control_campaign"), e.get("variant_campaign")) if c}

    @flask.post("/autopilot/<client_id>/prepare")
    def autopilot_prepare(client_id):
        """Stage 4a: read the control from Meta and show EXACTLY what the variant would change. Nothing is created."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        st_ = autopilot_state(client_id)
        prop = next((p for p in st_["proposals"] if p["key"] == body.get("key")), None)
        if not prop:
            abort(404, "That proposal isn't supported by your data any more.")
        if prop.get("not_a_split_test"):
            abort(400, "This one is a structure fix, not a split test: apply it in Ads Manager (merge the ad sets).")
        control = str(body.get("control_campaign") or prop.get("control_campaign") or "")
        if control not in {l["campaign_id"] for l in st_["launches"]}:
            abort(400, "Pick the control: a live campaign published through ProAds.")
        if control in busy_campaigns(client_id):
            abort(409, "That campaign is already part of another test. One test per campaign keeps control groups clean.")
        change = {k: (str(v).strip() or None) for k, v in (body.get("change") or {}).items() if k in ("message", "name", "link") and v}
        mt = meta_test_for(client_id)
        try:
            snap = mt.snapshot(control)
        except autopilot.MetaTestError as e:
            abort(502, str(e))
        if not change and prop["kind"] in ("creative", "product", "offer"):
            ai = state.ai or MetaAI()
            if ai.available:
                ld = ((snap["ads"][0].get("creative") or {}).get("object_story_spec") or {}).get("link_data") or {} if snap["ads"] else {}
                try:
                    reply = ai.chat("campaign_builder", [
                        {"role": "developer", "content": "Rewrite ONE Meta ad for a controlled test. Change only what the brief "
                         "says; keep the offer and facts unless the brief is about the offer. Never invent prices, results "
                         "or discounts. English. Reply with only JSON {\"message\": str (max 300 chars), \"name\": str (max 40 chars)}."},
                        {"role": "user", "content": json.dumps({"change": prop["change"], "why": prop["why"],
                                                                 "current_text": ld.get("message"), "current_headline": ld.get("name")})}],
                        max_completion_tokens=800)
                    t = reply.text
                    j = json.loads(t[t.find("{"):t.rfind("}") + 1])
                    change = {"message": str(j.get("message", ""))[:300] or None, "name": str(j.get("name", ""))[:40] or None}
                except Exception as e:
                    log.info("autopilot copy draft failed: %s", e)
        if prop["kind"] == "landing" and not change.get("link"):
            abort(400, "Give the new landing page link for the variant.")
        if not any(change.values()):
            abort(400, "Write the variant's text, headline or link (the one thing that changes).")
        preview = autopilot.MetaTest.preview(snap, change)
        if not preview:
            abort(400, "The variant would be identical to the control. Change the text, headline or link.")
        plan = {"proposal": {k: prop[k] for k in ("key", "kind", "label", "change", "why", "benefit_text", "unchanged", "measure")},
                "change": change, "preview": preview,
                "control": {"campaign_id": control, "adsets": len(snap["adsets"]), "ads": len(snap["ads"]),
                            "daily_budget": sum(float(a.get("daily_budget") or 0) for a in snap["adsets"])
                            / (1 if ads_currency(client_id).upper() in meta_ads.ZERO_DECIMAL else 100)}}
        with state.lock:
            eid = state.experiments.add_proposal(client_id, {**prop, "budget": {**(prop["budget"] or {})}}, plan, control)
        return {"id": eid, "plan": plan, "budget": prop["budget"]}

    @flask.post("/autopilot/<client_id>/dismiss")
    def autopilot_dismiss(client_id):
        """Owner rejects a proposal without testing it: recorded, and never proposed again."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        st_ = autopilot_state(client_id)
        prop = next((p for p in st_["proposals"] if p["key"] == body.get("key")), None)
        if not prop:
            abort(404, "No such proposal.")
        with state.lock:
            eid = state.experiments.add_proposal(client_id, prop, {"proposal": {k: prop[k] for k in ("key", "kind", "label", "change", "why")},
                                                                     "dismissed": True}, prop.get("control_campaign") or "")
            state.experiments.decide(client_id, eid, "reject", str(body.get("reason") or "Rejected by the owner without a test")[:300])
        return {"dismissed": True}

    @flask.post("/autopilot/<client_id>/experiments/<int:eid>/approve")
    def autopilot_approve(client_id, eid):
        """Stage 4b (approval 1): create the variant in Meta, PAUSED, with Meta's A/B test. Nothing goes live."""
        state.require_key(client_id)
        if (request.get_json(silent=True) or {}).get("confirm") is not True:
            abort(400, 'Approval needed: send {"confirm": true}')
        with state.lock:
            e = state.experiments.get(client_id, eid)
            launches = state.launches.list(client_id)
        if not e or e["status"] != "proposed":
            abort(404, "No proposed test with that number.")
        with state.lock:
            others = [x for x in state.experiments.list(client_id) if x["id"] != eid and x["status"] in ACTIVE_EXP + ("planned",)]
        if any(e["control_campaign"] in (x.get("control_campaign"), x.get("variant_campaign")) for x in others):
            abort(409, "The control is already in another active test. One test per campaign keeps control groups clean.")
        control = next((l for l in launches if l["campaign_id"] == e["control_campaign"]), None)
        if not control:
            abort(404, "The control campaign is no longer in ProAds.")
        plan = e["plan"] or {}
        change = dict(plan.get("change") or {})
        # the variant gets its own tracking tag, so real sales can be told apart from the control's
        ctl_slug = control.get("utm_slug") or meta_ads._slug(control.get("name", ""), 30)
        var_slug = f"{ctl_slug[:22]}-test{eid}"
        mt = meta_test_for(client_id)
        try:
            snap = mt.snapshot(control["campaign_id"])
            base_link = change.get("link") or next((((a.get("creative") or {}).get("object_story_spec") or {}).get("link_data", {}).get("link")
                                                   for a in snap["ads"]), None)
            if base_link:
                from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
                u = urlparse(base_link)
                q = dict(parse_qsl(u.query))
                q["utm_campaign"] = var_slug
                if q.get("utm_content"):
                    q["utm_content"] = q["utm_content"].replace(ctl_slug, var_slug, 1)
                change["link"] = urlunparse(u._replace(query=urlencode(q)))
            made = mt.create_paused(snap, change, f"ProAds test {eid}: {plan.get('proposal', {}).get('label', '')}", 14)
        except autopilot.MetaTestError as ex:
            abort(502, str(ex))
        with state.lock:
            state.launches.add(client_id, {"campaign_id": made["variant_campaign"], "name": f"{control.get('name', '')} · test {eid}",
                                           "ad_sets": [], "ads": [a["ad_id"] for a in made["ads"]], "status": "PAUSED",
                                           "conversion": control.get("conversion"), "utm_slug": var_slug, "experiment": eid})
            state.experiments.set_fields(client_id, eid, status="approved", variant_campaign=made["variant_campaign"],
                                         split_test_id=made.get("split_test_id"), meta=made)
        return {"status": "approved", **made, "live": False}

    @flask.post("/autopilot/<client_id>/experiments/<int:eid>/start")
    def autopilot_start(client_id, eid):
        """Approval 2: switch the variant on. The control must already be live; budgets are untouched."""
        state.require_key(client_id)
        if (request.get_json(silent=True) or {}).get("confirm") is not True:
            abort(400, 'Approval needed: send {"confirm": true}')
        with state.lock:
            e = state.experiments.get(client_id, eid)
            launches = {l["campaign_id"]: l for l in state.launches.list(client_id)}
        if not e or e["status"] != "approved":
            abort(404, "No approved test with that number.")
        if (launches.get(e["control_campaign"]) or {}).get("status") != "ACTIVE":
            abort(409, "Switch the control campaign on first (Go live), so both sides run at the same time.")
        try:
            meta_test_for(client_id).set_status(e["variant_campaign"], "ACTIVE")
        except autopilot.MetaTestError as ex:
            abort(502, str(ex))
        with state.lock:
            state.launches.set_status(client_id, e["variant_campaign"], "ACTIVE")
            state.experiments.set_fields(client_id, eid, status="running", started_at=int(time.time()))
        return {"status": "running"}

    @flask.post("/autopilot/<client_id>/experiments/<int:eid>/pause-variant")
    def autopilot_pause(client_id, eid):
        """Owner-approved stop (e.g. the loss limit was reached). Pausing never needs a second approval to be safe."""
        state.require_key(client_id)
        if (request.get_json(silent=True) or {}).get("confirm") is not True:
            abort(400, 'Approval needed: send {"confirm": true}')
        with state.lock:
            e = state.experiments.get(client_id, eid)
        if not e or not e.get("variant_campaign"):
            abort(404, "No test with a variant.")
        try:
            meta_test_for(client_id).set_status(e["variant_campaign"], "PAUSED")
        except autopilot.MetaTestError as ex:
            abort(502, str(ex))
        with state.lock:
            state.launches.set_status(client_id, e["variant_campaign"], "PAUSED")
        return {"variant": "PAUSED"}

    @flask.get("/leaks/<client_id>")
    def leaks_endpoint(client_id):
        """Where the business loses money outside winning new customers, ranked by AED a month."""
        state.require_key(client_id)
        return leaks_for(client_id)

    def leaks_for(client_id):
        cur = state.config(client_id).get("currency", "AED")
        losing = []
        try:
            eng_out = engines_for(client_id)
            losing = [{"campaign_id": c["campaign_id"], "name": c.get("name", ""), "spend": c["spend"],
                       **{k: c["verdict"].get(k) for k in ("label", "confidence", "cpa")}}
                      for c in eng_out.get("campaigns", []) if c.get("verdict", {}).get("verdict") == "losing" and c.get("spend")]
        except Exception as e:
            log.info("losing ads for leaks skipped: %s", e)
        econ = economics_for(client_id)                       # takes the lock itself: not nested
        with state.lock:
            eng = state.engine(client_id)
            since = (datetime.now(timezone.utc).date() - timedelta(days=leaks.LOOKBACK_DAYS - 1)).isoformat()
            return leaks.build_leaks(eng, cur, state.unpaid.since(client_id, since), econ, losing)

    @flask.get("/forecast/<client_id>")
    def forecast_endpoint(client_id):
        """Next 30 days of real revenue (sales minus refunds), with a tested range."""
        state.require_key(client_id)
        cur = state.config(client_id).get("currency", "AED")
        with state.lock:
            eng = state.engine(client_id)
            purchases = list(eng.store.purchases(client_id))
            rows = [(p.occurred_at.date(), p.amount - eng.store.refunded_amount(client_id, p.external_id)) for p in purchases]
        if not rows:
            return forecast.build_forecast([], 0, datetime.now(timezone.utc).date(), cur)
        today = datetime.now(timezone.utc).date()
        last = max(d for d, _ in rows)
        end = today if (today - last).days < 30 else last          # old uploads: forecast from where the data ends
        out = forecast.build_forecast([r for r in rows if r[0] <= end], len(purchases), end, cur)
        out["live"] = end == today
        return out

    @flask.get("/dashboard/<client_id>")
    def dashboard_endpoint(client_id):
        """Home: a period vs the one before (?period=today|7|30|90|365), plus a setup guide."""
        state.require_key(client_id)
        cfg = state.config(client_id)
        if is_admin(client_id):
            with state.lock:
                return proads_dashboard(request.args.get("period", "30"))
        with state.lock:
            out = build_dashboard(state.engine(client_id), request.args.get("period", "30"),
                                  currency=cfg.get("currency", "AED"), cost_share=state.signals.cost_share(client_id))
            codes = len(state.store.promos(client_id))
            launches = state.launches.list(client_id)
            conn = meta_connect.public_view(state.meta_conns.get(client_id))
            shop = state.store.shop_for(client_id)
            plan = state.billing.active(client_id)
            out["ads_access"] = state.billing.ads_access(client_id) if billing.available() and not is_admin(client_id) else None
        out["campaigns"] = [{k: l.get(k) for k in ("campaign_id", "name", "status", "daily_budget", "currency",
                                                   "manager_url")} for l in launches[:5]]
        with state.lock:
            tt_pixel = state.store.db.execute("SELECT 1 FROM tiktok_pixels WHERE client_id=? AND active=1", (client_id,)).fetchone()
            tt_ads = state.tiktok_ads.get(client_id)
            tt_launch = state.store.db.execute("SELECT 1 FROM tiktok_launches WHERE client_id=? LIMIT 1", (client_id,)).fetchone()
            meta_send = state.connected_meta(client_id)
        out["setup"] = [
            {"label": "Bring in your sales", "done": out["has_data"] or bool(shop), "href": "#/upload",
             "how": "Connect Shopify or upload a sales list"},
            {"label": "Send sales to your ad platforms", "done": bool(tt_pixel or meta_send), "href": "#/upload",
             "how": "Add your TikTok Pixel or Meta Pixel, so the ads learn from real buyers"},
            {"label": "Connect your ad account", "done": bool((tt_ads and tt_ads["advertiser_id"]) or conn.get("ready")) or is_admin(client_id),
             "href": "#/upload", "how": "TikTok, Facebook or Instagram, to see spend and launch campaigns"},
            {"label": "Launch your first campaign", "done": bool(launches or tt_launch), "href": "#/assistant",
             "how": "ProAds builds it, you press Go live"},
        ]
        if not is_admin(client_id) and billing.available():
            out["setup"].append({"label": "Choose your plan", "done": plan, "href": "#/billing",
                                 "how": "Free trial, cancel any time"})
        return out

    @flask.get("/audience/<client_id>")
    def buyer_list(client_id):
        """Buyer list for Meta / TikTok customer-list audiences: ?format=summary | meta | tiktok_email | tiktok_phone.
        Paid customers only, refunds taken off, every email and phone hashed (SHA-256) on the server."""
        state.require_key(client_id)
        fmt = request.args.get("format", "summary")
        with state.lock:
            rows = audiences.buyers(state.store, client_id)
        if fmt == "summary":
            return audiences.summary(rows)
        if fmt not in ("meta", "tiktok_email", "tiktok_phone"):
            abort(400, "format must be summary, meta, tiktok_email or tiktok_phone")
        body = audiences.meta_csv(rows) if fmt == "meta" else audiences.tiktok_txt(rows, fmt.split("_")[1])
        name = export.filename(state.config(client_id).get("name", client_id), "buyers", "csv" if fmt == "meta" else "txt")
        name = name.replace("proads-report-", f"proads-{fmt.replace('_', '-')}-")
        resp = Response(body, mimetype="text/csv" if fmt == "meta" else "text/plain")
        resp.headers["Content-Disposition"] = f'attachment; filename="{name}"'
        resp.headers["Cache-Control"] = "no-store"
        log.info("buyer list %s downloaded for %s (%d buyers)", fmt, client_id, len(rows))
        return resp

    # ---------------- ProAds Impact: the difference ProAds makes, in percentages ----------------
    def impact_started_at(client_id: str) -> Optional[datetime]:
        db = state.store.db
        firsts = [db.execute("SELECT MIN(at) FROM capi_log WHERE client_id=? AND mode='live' AND COALESCE(received,0)>0 AND error IS NULL",
                             (client_id,)).fetchone()[0],
                  db.execute("SELECT MIN(sent_at) FROM tiktok_delivered WHERE client_id=? AND status='accepted'", (client_id,)).fetchone()[0]]
        firsts = [x for x in firsts if x]
        return datetime.fromtimestamp(min(firsts), timezone.utc) if firsts else None

    def meta_spend(client_id: str, since: str, until: str) -> Optional[float]:
        s = state.ads_settings(client_id, is_admin(client_id))
        if not s or not s.get("ad_account"):
            return None
        acct = str(s["ad_account"]) if str(s["ad_account"]).startswith("act_") else "act_" + str(s["ad_account"])
        try:
            r = state.ads_http.get(f"https://graph.facebook.com/{meta_ads.settings()['version']}/{acct}/insights",
                                   params={"access_token": s["token"], "fields": "spend", "level": "account",
                                           "time_range": json.dumps({"since": since, "until": until})}, timeout=20)
            body = r.json()
            if r.status_code != 200 or "error" in body:
                return None
            return sum(float(x.get("spend") or 0) for x in body.get("data") or [])
        except Exception:
            return None

    def tiktok_spend(client_id: str, since: str, until: str) -> Optional[float]:
        with state.lock:
            row = state.tiktok_ads.get(client_id)
        if not row or not row["advertiser_id"]:
            return None
        try:
            live = tiktok_api.live_summary(tt_http(), tt_token(client_id, row), row["advertiser_id"], since, until)
            return sum(d["spend"] for d in live["days"].values())
        except Exception:
            return None

    def health_alerts(client_id: str) -> list[dict]:
        """Problems worth a red line on Home and in the morning email: ads spending with no paid orders coming in,
        and sales not being accepted by Meta or TikTok."""
        out = []
        now = time.time()
        with state.lock:
            eng = state.engine(client_id)
            purchases = eng.store.purchases(client_id)
            last_sale = max((p.occurred_at.timestamp() for p in purchases), default=None)
            week = int(now - 7 * 86400)
            tt_sent, tt_ok = state.store.db.execute(
                "SELECT COUNT(*), COALESCE(SUM(CASE WHEN status='accepted' THEN 1 ELSE 0 END),0) FROM tiktok_delivered"
                " WHERE client_id=? AND event_id NOT LIKE '%refund%' AND sent_at>=?", (client_id, week)).fetchone()
            m_sent, m_ok = state.store.db.execute(
                "SELECT COALESCE(SUM(purchases),0), COALESCE(SUM(CASE WHEN error IS NULL AND COALESCE(received,0)>0 THEN purchases ELSE 0 END),0)"
                " FROM capi_log WHERE client_id=? AND mode='live' AND at>=?", (client_id, week)).fetchone()
            tt_link = state.tiktok_ads.get(client_id)
        spend3 = None
        if tt_link and tt_link["advertiser_id"]:
            try:
                live = tiktok_live_data(client_id, "7")
                days = sorted((live.get("dates") or []))[-3:]
                spend3 = sum(v for d, v in zip(live.get("dates") or [], (live.get("series") or {}).get("spend") or []) if d in days)
            except Exception:
                spend3 = None
        days_quiet = (now - last_sale) / 86400 if last_sale else None
        if spend3 and spend3 >= 100 and (days_quiet is None or days_quiet >= 3):
            out.append({"level": "bad", "text": f"TikTok spent {spend3:,.0f} in the last 3 days and ProAds received no paid orders"
                        + (f" for {int(days_quiet)} days." if days_quiet else "."),
                        "fix": "Check the Shopify connection on Connect. If sales are coming in fine, the ads aren't selling: change the videos or the offer."})
        hit = state.ads_cache.get(("impact", client_id))           # Meta's own match score, when Impact already read it
        mq = ((hit[1] or {}).get("meta") or {}) if hit else {}
        if isinstance(mq, dict) and mq.get("match_quality") is not None and mq["match_quality"] < 6:
            out.append({"level": "bad", "text": f"Meta can match only {mq['match_quality']:.1f}/10 of your purchases to people.",
                        "fix": "More orders with email and phone (Shopify customer data access) raise it. Fix this before raising budgets."})
        try:                                                  # one or two ads per campaign: the platform has little to test
            since3 = (datetime.now(timezone.utc) - timedelta(days=3)).date().isoformat()
            by_camp = {}
            for r in state.windsor.spend_by_ad(client_id, since3):
                if (r.get("spend") or 0) > 0:
                    by_camp.setdefault(r.get("campaign") or r.get("campaign_id") or "a campaign", set()).add(r["ad_id"])
            thin = [(c, len(a)) for c, a in by_camp.items() if len(a) < 3]
            if thin:
                c, n = thin[0]
                out.append({"level": "warn", "text": f"\u201c{c}\u201d is running only {n} ad{'s' if n != 1 else ''}.",
                            "fix": "Add 3 to 5 clearly different videos (different hooks, people, angles) so TikTok can find what sells."})
        except Exception:
            pass
        try:                                                  # a video people stop clicking: CTR last 3 days vs the 4 before
            today_ = datetime.now(timezone.utc).date()
            d3, d7 = (today_ - timedelta(days=3)).isoformat(), (today_ - timedelta(days=7)).isoformat()
            with state.lock:
                rows = state.store.db.execute(
                    "SELECT ad_id, MAX(ad_name), SUM(CASE WHEN day>=? THEN impressions ELSE 0 END), SUM(CASE WHEN day>=? THEN clicks ELSE 0 END),"
                    " SUM(CASE WHEN day<? THEN impressions ELSE 0 END), SUM(CASE WHEN day<? THEN clicks ELSE 0 END)"
                    " FROM tiktok_spend WHERE client_id=? AND day>=? GROUP BY ad_id", (d3, d3, d3, d3, client_id, d7)).fetchall()
            for ad_id, name, i_new, c_new, i_old, c_old in rows:
                if i_new >= 2000 and i_old >= 2000 and c_old:
                    ctr_new, ctr_old = c_new / i_new, c_old / i_old
                    if ctr_new < ctr_old * 0.6:
                        out.append({"level": "warn", "text": f"Ad \u201c{name or ad_id}\u201d is getting tired: clicks per view fell from "
                                    f"{ctr_old * 100:.1f}% to {ctr_new * 100:.1f}% in the last 3 days.",
                                    "fix": "Add a new video with a different opening. Don't edit the old one; turn it off once the new one runs."})
                        break
        except Exception:
            pass
        for name, sent, ok in (("TikTok", tt_sent, tt_ok), ("Meta", m_sent, m_ok)):
            if sent >= 5 and ok / sent < 0.9:
                out.append({"level": "bad", "text": f"{name} accepted only {ok} of {sent} sales sent in the last 7 days.",
                            "fix": "Open Tracking to see the reason, then fix the Pixel or token on Connect."})
        return out
    state.health_alerts = health_alerts

    @flask.get("/alerts/<client_id>")
    def alerts_view(client_id):
        state.require_key(client_id)
        return {"alerts": health_alerts(client_id)}

    @flask.post("/sales/<client_id>/add")
    def add_sale(client_id):
        """One sale that didn't happen on the website (WhatsApp, Instagram DM, phone, store), typed in 10 seconds.
        It is sent to Meta with the matching source (chat, phone_call, physical_store) so it counts as real, offline
        volume. It isn't sent to the TikTok website Pixel, which is only for website purchases."""
        state.require_key(client_id)
        b = request.get_json(silent=True) or {}
        try:
            amount = float(b.get("amount"))
        except (TypeError, ValueError):
            abort(400, "Enter the amount paid.")
        if amount <= 0 or amount > 1_000_000:
            abort(400, "Enter the amount paid.")
        where = str(b.get("where") or "whatsapp")
        channel = {"whatsapp": "chat", "instagram": "chat", "phone": "phone_call", "store": "physical_store"}.get(where)
        if not channel:
            abort(400, "Choose where the sale happened.")
        email, phone = (str(b.get("email") or "").strip()[:200] or None), (str(b.get("phone") or "").strip()[:40] or None)
        if not (email or phone):
            abort(400, "Add the customer's phone or email, so Meta can match the sale.")
        day = str(b.get("date") or "")[:10]
        try:
            when = datetime.fromisoformat(day).replace(hour=12, tzinfo=timezone.utc) if day else datetime.now(timezone.utc)
        except ValueError:
            abort(400, "Date must look like 2026-11-21.")
        if when > datetime.now(timezone.utc) + timedelta(minutes=5) or when < datetime.now(timezone.utc) - timedelta(days=60):
            abort(400, "Use a date in the last 60 days.")
        cur = (str(b.get("currency") or state.config(client_id).get("currency", "AED"))[:3]).upper()
        product = str(b.get("product") or "").strip()[:120]
        p = Payment(client_id=client_id, source="manual", external_id="m-" + secrets.token_hex(6), kind="purchase", amount=round(amount, 2),
                    currency=cur, occurred_at=when, email=email, phone=phone, channel=channel, utm_source=where, utm_medium="offline",
                    items=[LineItem(sku=product, name=product, quantity=1, unit_price=round(amount, 2))] if product else [],
                    payment_method={"whatsapp": "WhatsApp order", "instagram": "Instagram DM order", "phone": "Phone order", "store": "In store"}[where])
        res = state.ingest(client_id, [p])
        return {"ok": True, "added": res.get("new", 0), "order": p.external_id[-8:]}

    @flask.get("/orders-trace/<client_id>")
    def orders_trace(client_id):
        """The last 30 orders and what happened to each: paid, refunded, sent to Meta, sent to TikTok (and the
        reason if TikTok refused it). Amounts and order numbers only, no customer details."""
        state.require_key(client_id)
        with state.lock:
            eng = state.engine(client_id)
            rows = []
            for src, ext, amount, cur, at, sent_meta, data in state.store.db.execute(
                    "SELECT source, external_id, amount, currency, occurred_at, sent_to_meta, data FROM payments"
                    " WHERE client_id=? AND kind='purchase' ORDER BY occurred_at DESC LIMIT 30", (client_id,)).fetchall():
                try:
                    dd = json.loads(data or "{}")
                except ValueError:
                    dd = {}
                rows.append((src, ext, amount, cur, at, sent_meta, dd.get("payment_method"), dd.get("utm_source"),
                             None if dd.get("gclid") and not dd.get("ttclid") else dd.get("ttclid"), dd.get("fbclid"), dd.get("gclid")))
            tt = {r[0]: (r[1], r[2]) for r in state.store.db.execute(
                "SELECT event_id, status, reason FROM tiktok_delivered WHERE client_id=? AND event_id NOT LIKE '%refund%'", (client_id,))}
            meta_live = bool(state.connected_meta(client_id))
            tt_on = bool(state.store.db.execute("SELECT 1 FROM tiktok_pixels WHERE client_id=? AND active=1", (client_id,)).fetchone())
            out = []
            for src, ext, amount, cur, at, sent_meta, pm, utm, ttc, fbc, gc in rows:
                ref = eng.store.refunded_amount(client_id, ext)
                t = tt.get(str(ext)[:200])
                out.append({"order": str(ext)[-8:], "source": src, "amount": amount, "currency": cur, "at": at,
                            "payment": pm or "", "refunded": round(ref, 2),
                            "from_ad": "Google ad" if gc and not (ttc or fbc) else "TikTok ad" if ttc else "Facebook / Instagram ad" if fbc else
                            {"tiktok": "TikTok", "instagram": "Instagram", "ig": "Instagram", "facebook": "Facebook", "fb": "Facebook",
                             "whatsapp": "WhatsApp", "snapchat": "Snapchat", "google": "Google"}.get((utm or "").lower(), (utm or "").title()) or "Direct / unknown",
                            "meta": "sent" if sent_meta else ("waiting" if meta_live else "not connected"),
                            "tiktok": (t[0] if t else ("waiting" if tt_on else "not connected")), "tiktok_reason": (t[1] if t else None)})
        return {"orders": out}

    def order_breakdown(client_id: str) -> dict:
        """Where the Audit's order count comes from, so it can be set against Shopify's. Every purchase ProAds holds is in exactly one row."""
        names = {"shopify": "Shopify", "stripe": "Stripe", "csv": "Uploaded file", "woocommerce": "WooCommerce"}
        out: dict = {"shopify_paid": 0, "shopify_refunded": 0, "other": {}, "other_refunded": 0, "total": 0, "first": None}
        with state.lock:
            eng = state.engine(client_id)
            twins = {(r[0], r[1]) for r in state.store.db.execute(
                "SELECT kept_source, kept_id FROM merged_payments WHERE client_id=? AND source='shopify'", (client_id,))}
            for p in eng.store.purchases(client_id):
                out["total"] += 1
                d = p.occurred_at.date().isoformat()
                out["first"] = d if not out["first"] or d < out["first"] else out["first"]
                refunded_all = p.amount - eng.store.refunded_amount(client_id, p.external_id) <= 0.005
                if p.source == "shopify" or (p.source, p.external_id) in twins:
                    out["shopify_refunded" if refunded_all else "shopify_paid"] += 1
                elif refunded_all:
                    out["other_refunded"] += 1
                else:
                    n = names.get(p.source, (p.source or "other").title())
                    out["other"][n] = out["other"].get(n, 0) + 1
        out["other_paid"] = sum(out["other"].values())
        return out

    def shopify_numbers(client_id: str, start: str) -> dict:
        """Exact figures from this shop's Shopify orders since `start` (a date): paid orders, money kept after refunds, how many came
        from a TikTok or Meta ad click, and checkouts started. A Shopify order that was kept as its Stripe twin still counts as Shopify."""
        first = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
        out = {"known": False, "orders": 0, "revenue": 0.0, "refunded": 0.0, "from_tiktok": 0, "from_meta": 0, "checkouts": None}
        by: dict = {}
        names = {"instagram": "Instagram", "ig": "Instagram", "facebook": "Facebook", "fb": "Facebook", "whatsapp": "WhatsApp",
                 "snapchat": "Snapchat", "google": "Google", "tiktok": "TikTok"}

        def origin(p) -> str:
            ad = proads_results.from_ads(p)
            if ad == "tiktok":
                return "TikTok ad"
            if ad == "meta":
                return "Meta ad (Facebook / Instagram)"
            if getattr(p, "gclid", None):
                return "Google ad"
            u = (p.utm_source or "").strip().lower()
            return names.get(u, u.title()) if u else "Direct / unknown"
        with state.lock:
            eng = state.engine(client_id)
            twins = {(r[0], r[1]) for r in state.store.db.execute(
                "SELECT kept_source, kept_id FROM merged_payments WHERE client_id=? AND source='shopify'", (client_id,))}
            purchases = eng.store.purchases(client_id)
            out["known"] = bool(twins) or any(p.source == "shopify" for p in purchases)
            for p in purchases:
                if not (p.source == "shopify" or (p.source, p.external_id) in twins) or p.occurred_at < first:
                    continue
                ref = eng.store.refunded_amount(client_id, p.external_id)
                if p.amount - ref <= 0.005:
                    continue
                out["orders"] += 1
                out["revenue"] += p.amount - ref
                out["refunded"] += ref
                src = proads_results.from_ads(p)
                if src == "tiktok":
                    out["from_tiktok"] += 1
                elif src == "meta":
                    out["from_meta"] += 1
                o = by.setdefault(origin(p), {"orders": 0, "revenue": 0.0})
                o["orders"] += 1
                o["revenue"] += p.amount - ref
            try:
                if state.store.db.execute("SELECT 1 FROM checkouts WHERE client_id=? LIMIT 1", (client_id,)).fetchone():
                    out["checkouts"] = state.store.db.execute("SELECT COUNT(*) FROM checkouts WHERE client_id=? AND created_at>=?",
                                                              (client_id, int(first.timestamp()))).fetchone()[0]
            except Exception:
                pass
        out["revenue"], out["refunded"] = round(out["revenue"], 2), round(out["refunded"], 2)
        out["by_source"] = sorted(({"name": k, "orders": v["orders"], "revenue": round(v["revenue"], 2)} for k, v in by.items()),
                                  key=lambda x: (x["name"] == "Direct / unknown", -x["orders"]))
        return out

    def shopify_history(client_id: str) -> dict:
        """Every Shopify order ProAds holds, from the first to the last: totals, per month, per ad source, and how far back Shopify
        lets ProAds read (so a total is never mistaken for the shop's whole life when it is not)."""
        out = shopify_numbers(client_id, "2000-01-01")
        months: dict = {}
        first = last = None
        with state.lock:
            eng = state.engine(client_id)
            twins = {(r[0], r[1]) for r in state.store.db.execute(
                "SELECT kept_source, kept_id FROM merged_payments WHERE client_id=? AND source='shopify'", (client_id,))}
            for p_ in eng.store.purchases(client_id):
                if not (p_.source == "shopify" or (p_.source, p_.external_id) in twins):
                    continue
                kept = p_.amount - eng.store.refunded_amount(client_id, p_.external_id)
                if kept <= 0.005:
                    continue
                m = months.setdefault(p_.occurred_at.strftime("%Y-%m"), {"orders": 0, "revenue": 0.0})
                m["orders"] += 1
                m["revenue"] += kept
                first = p_.occurred_at if first is None or p_.occurred_at < first else first
                last = p_.occurred_at if last is None or p_.occurred_at > last else last
            shop = state.store.shop_for(client_id) or {}
        out["first_order"] = first.date().isoformat() if first else None
        out["last_order"] = last.date().isoformat() if last else None
        out["by_month_utc"] = [{"month": k, "orders": v["orders"], "revenue": round(v["revenue"], 2)} for k, v in sorted(months.items())]
        out["shopify_store"] = shop.get("shop") or None
        out["connected_on"] = datetime.fromtimestamp(shop["connected_at"], timezone.utc).date().isoformat() if shop.get("connected_at") else None
        scope = shop.get("scope") or ""
        out["history_limit"] = (None if "read_all_orders" in scope else
            "Shopify lets ProAds import only the last 60 days of orders (the read_all_orders permission is not granted), "
            "so this is NOT the shop's whole history. Older orders can be added from a Shopify orders export.") if shop else \
            "No Shopify store is connected to ProAds for this business: these are only orders that arrived by webhook or upload."
        return out

    @flask.get("/shopify-summary/<client_id>")
    def shopify_summary(client_id):
        """Shopify orders and money kept for a period (not cut off at ProAds sign-up), for the Tracking page."""
        state.require_key(client_id)
        period = request.args.get("period", "")
        days_n = {"today": 1, "7": 7, "30": 30, "90": 90}.get(period)
        if days_n:
            start = (datetime.now(timezone.utc).date() - timedelta(days=days_n - 1)).isoformat()
            out = shopify_numbers(client_id, start)
            out.pop("by_source", None)
            out["start"] = start
            out["history_limit"] = None
            return out
        out = shopify_history(client_id)
        out["start"] = out.get("first_order")
        return out

    @flask.get("/proads-results/<client_id>")
    def proads_results_view(client_id):
        """Home: only what ProAds did for this business since it signed up (campaigns, spend, paid orders from
        ProAds-tracked ads, real sales delivered to Meta and TikTok, buyers known)."""
        state.require_key(client_id)
        fresh = bool(request.args.get("fresh"))
        try:
            sync_tiktok_status(client_id, force=fresh)           # what TikTok really shows (at most every 2 min); drops the cache if it changed
        except Exception:
            log.exception("TikTok status check failed for %s", client_id)
        period = request.args.get("period", "")
        days_n = {"today": 1, "7": 7, "30": 30, "90": 90, "365": 365}.get(period)     # no period = everything since sign-up
        ckey = ("results", client_id, period) if days_n else ("results", client_id)
        hit = state.ads_cache.get(ckey)
        if hit and time.time() - hit[0] < 300 and not fresh:
            return hit[1]
        sync_launch_status(client_id, force=fresh)
        acct = state.accounts.get(client_id) or {}
        since = proads_results.parse_created(acct.get("created_at"))
        today = datetime.now(timezone.utc).date()
        if days_n:                                       # the same days as the period picker on Home, never before sign-up
            first = today - timedelta(days=days_n - 1)
            first = max(since.date(), first) if since else first
            since = datetime(first.year, first.month, first.day, tzinfo=timezone.utc)
        start = (since.date() if since else today - timedelta(days=89)).isoformat()
        with state.lock:
            eng = state.engine(client_id)
            purchases = eng.store.purchases(client_id)
            refunded = {p.external_id: eng.store.refunded_amount(client_id, p.external_id) for p in purchases}
            meta_l = state.launches.list(client_id)
            tt_rows = state.store.db.execute("SELECT campaign_id, data, status FROM tiktok_launches WHERE client_id=? AND status<>'REMOVED'",
                                             (client_id,)).fetchall()
            t0 = int(since.timestamp()) if since else 0
            meta_tried, sent_meta = state.store.db.execute(
                "SELECT COALESCE(SUM(purchases),0), COALESCE(SUM(CASE WHEN error IS NULL AND COALESCE(received,0)>0 THEN purchases ELSE 0 END),0)"
                " FROM capi_log WHERE client_id=? AND mode='live' AND at>=?", (client_id, t0)).fetchone()
            tt_tried, sent_tt = state.store.db.execute(
                "SELECT COUNT(*), COALESCE(SUM(CASE WHEN status='accepted' THEN 1 ELSE 0 END),0) FROM tiktok_delivered"
                " WHERE client_id=? AND event_id NOT LIKE '%refund%' AND sent_at>=?", (client_id, t0)).fetchone()
            try:
                n_buyers = len(audiences.buyers(eng.store, client_id))
            except Exception:
                n_buyers = None
            tt_link = state.tiktok_ads.get(client_id)
            if is_admin(client_id):
                # ProAds' own sales and sign-ups go to Meta and TikTok as the business "proads" (see emit_growth), not under this id
                db_ = state.store.db
                meta_tried, sent_meta = db_.execute("SELECT COUNT(*), COALESCE(SUM(CASE WHEN status='accepted' THEN 1 ELSE 0 END),0) FROM meta_delivery"
                                                    " WHERE client_id='proads' AND name='Purchase' AND created_at>=?", (t0,)).fetchone()
                tt_tried, sent_tt = db_.execute("SELECT COUNT(*), COALESCE(SUM(CASE WHEN status='accepted' THEN 1 ELSE 0 END),0) FROM tiktok_delivered"
                                                " WHERE client_id='proads' AND event_id NOT LIKE '%refund%' AND sent_at>=?", (t0,)).fetchone()
        camps = [{"platform": "Meta", "id": l["campaign_id"], "name": l.get("name") or l["campaign_id"], "status": l["status"]} for l in meta_l]
        camps += [{"platform": "TikTok", "id": cid_, "name": (json.loads(d or "{}").get("name") or cid_), "status": st} for cid_, d, st in tt_rows]
        spend, known = {"spend": 0.0, "clicks": 0}, False
        by_pl = {"tiktok": {"spend": 0.0, "clicks": 0, "known": False}, "meta": {"spend": 0.0, "clicks": 0, "known": False}}
        tt_ids = [c["id"] for c in camps if c["platform"] == "TikTok"]
        if tt_ids and tt_link and tt_link["advertiser_id"]:
            try:
                t = tiktok_api.campaign_totals(tt_http(), tt_token(client_id, tt_link), tt_link["advertiser_id"], tt_ids, start, today.isoformat())
                spend["spend"] += t["spend"]; spend["clicks"] += t["clicks"]; known = True
                by_pl["tiktok"].update(spend=float(t["spend"]), clicks=int(t["clicks"]), known=True)
            except Exception as e:
                log.warning("ProAds results: TikTok campaigns for %s: %s", client_id, e)
        meta_ids = [c["id"] for c in camps if c["platform"] == "Meta"]
        s_ = state.ads_settings(client_id, is_admin(client_id)) if meta_ids else None
        if meta_ids and not s_:
            log.warning("ProAds results: no Meta ad account settings for %s, so Meta spend is not shown", client_id)
        for mid in meta_ids if s_ else []:
            try:
                r = state.ads_http.get(f"https://graph.facebook.com/{meta_ads.settings()['version']}/{mid}/insights",
                                       params={"access_token": s_["token"], "fields": "spend,clicks",
                                               "time_range": json.dumps({"since": start, "until": today.isoformat()})}, timeout=20)
                body = r.json()
                if r.status_code == 200 and "error" not in body:
                    for x in body.get("data") or []:
                        spend["spend"] += float(x.get("spend") or 0); spend["clicks"] += int(float(x.get("clicks") or 0))
                        by_pl["meta"]["spend"] += float(x.get("spend") or 0); by_pl["meta"]["clicks"] += int(float(x.get("clicks") or 0))
                    known = True
                    by_pl["meta"]["known"] = True
                else:
                    log.warning("ProAds results: Meta spend for %s campaign %s not readable: %s", client_id, mid, str((body.get("error") or {}).get("message") or r.status_code)[:200])
            except Exception as e:
                log.warning("ProAds results: Meta spend for %s campaign %s failed: %s", client_id, mid, e)
        spend["known"] = known or not camps
        spend["by_platform"] = by_pl
        out = proads_results.build(purchases, lambda p: refunded.get(p.external_id, 0.0), since, camps, spend,
                                   {"meta": sent_meta, "tiktok": sent_tt}, n_buyers)
        out["currency"] = state.config(client_id).get("currency", "AED")
        out["meta_sent_total"], out["tiktok_sent_total"] = meta_tried, tt_tried
        out["window"] = {"start": start, "end": today.isoformat(), "period": period if days_n else "all"}
        out["shopify"] = shopify_numbers(client_id, start)
        wk = int(time.time() - 7 * 86400)
        with state.lock:
            out["tiktok_7d"] = state.store.db.execute("SELECT COUNT(*) FROM tiktok_delivered WHERE client_id=? AND status='accepted'"
                                                      " AND event_id NOT LIKE '%refund%' AND sent_at>=?", (client_id, wk)).fetchone()[0]
            out["tiktok_split"] = None
            out["meta_7d"] = state.store.db.execute("SELECT COALESCE(SUM(purchases),0) FROM capi_log WHERE client_id=? AND mode='live'"
                                                    " AND error IS NULL AND COALESCE(received,0)>0 AND at>=?", (client_id, wk)).fetchone()[0]
        if tt_link and tt_link["advertiser_id"]:                 # purchase campaigns running at once share the same buyers
            try:
                live = tiktok_live_data(client_id, "7")
                active = [c for c in live.get("campaigns", []) if c.get("on") and not c.get("promote")   # switched on AND
                          and (c.get("spend") or 0) > 0]                                             # actually spending
                rt = re.compile(r"retarget|remarket|\brt\b|returning|existing|إعادة", re.I)
                prospecting = [c for c in active if not rt.search(str(c.get("name") or ""))]   # one retargeting campaign is fine
                out["tiktok_split"] = len(prospecting) if len(prospecting) > 1 else None
            except Exception:
                pass
        wk_dt = datetime.now(timezone.utc) - timedelta(days=7)          # health score per platform that gets sales
        recent = [p for p in purchases if p.occurred_at >= wk_dt and p.amount - refunded.get(p.external_id, 0.0) > 0.005]
        def share(fn):
            return (sum(1 for p in recent if fn(p)) / len(recent)) if recent else None
        with state.lock:
            tt_sent7 = state.store.db.execute("SELECT COUNT(*) FROM tiktok_delivered WHERE client_id=? AND event_id NOT LIKE '%refund%'"
                                              " AND sent_at>=?", (client_id, wk)).fetchone()[0]
            m_sent7 = state.store.db.execute("SELECT COALESCE(SUM(purchases),0) FROM capi_log WHERE client_id=? AND mode='live' AND at>=?",
                                             (client_id, wk)).fetchone()[0]
        out["learning_budget"] = round(50 * out["cost_per_order"] / 7) if out.get("cost_per_order") else None
        out["health"] = {}
        if tt_tried:
            out["health"]["TikTok"] = proads_results.health_score(out["tiktok_7d"], tt_sent7,
                                                                  share(lambda p: p.email or p.phone or p.ttclid), out.get("tiktok_split"))
        if meta_tried:
            out["health"]["Meta"] = proads_results.health_score(out["meta_7d"], m_sent7,
                                                                share(lambda p: p.email or p.phone or p.fbclid or p.fbc or p.fbp), None)
        state.ads_cache[ckey] = (time.time(), out)
        return out

    INTERNAL_MAILS = ("installed", "camp_baseline")

    @flask.get("/activity/<client_id>")
    def activity_view(client_id):
        """Home: what ProAds did for this business. Recorded facts only (sales sent, campaigns published, emails sent, problems
        ProAds saw at TikTok). Nothing estimated; what ProAds is not sure of is left out."""
        state.require_key(client_id)
        from zoneinfo import ZoneInfo
        try:
            tz = ZoneInfo(state.config(client_id).get("timezone") or "Asia/Dubai")
        except Exception:
            tz = ZoneInfo("Asia/Dubai")
        day = lambda ts: datetime.fromtimestamp(ts, tz).date().isoformat()
        plural = lambda n, w: f"{n:,} {w}" + ("" if n == 1 else "s")
        n_days = {"today": 1, "7": 7, "30": 30, "90": 90, "365": 365}.get(request.args.get("period", ""))
        cutoff = 0
        if n_days:                                                      # from the start of the local day, n_days back
            first_day = datetime.now(tz).date() - timedelta(days=n_days - 1)
            cutoff = int(datetime(first_day.year, first_day.month, first_day.day, tzinfo=tz).timestamp())
        items, counts = [], {}
        with state.lock:
            db = state.store.db
            tt = db.execute("SELECT sent_at, status, reason, event_id FROM tiktok_delivered WHERE client_id=? ORDER BY sent_at DESC LIMIT 800",
                            (client_id,)).fetchall()
            meta = db.execute("SELECT at, purchases, received, error FROM capi_log WHERE client_id=? AND mode='live' AND COALESCE(sent,0)>0"
                              " ORDER BY at DESC LIMIT 200", (client_id,)).fetchall()
            mails = db.execute("SELECT kind, sent_at FROM client_mails WHERE client_id=? ORDER BY sent_at DESC LIMIT 400", (client_id,)).fetchall()
            tt_l = state.tiktok_launches.list(client_id)
            meta_l = db.execute("SELECT data, created_at FROM ad_launches WHERE client_id=?", (client_id,)).fetchall()
            logged = state.activity.recent(client_id, 100)
            bad = (state.ads_cache.get(("ttgroups", client_id)) or (0, []))
            bal_mail = db.execute("SELECT sent_at FROM client_mails WHERE client_id=? AND kind='tt_balance' ORDER BY sent_at DESC LIMIT 1",
                                  (client_id,)).fetchone()
        grp: dict = {}
        for at, status, reason, eid in tt:                              # sales sent to TikTok, one line per day and outcome
            if "refund" in str(eid) and status != "refunded":
                continue
            kind = "accepted" if status == "accepted" else "refunded" if status == "refunded" else "rejected"
            g = grp.setdefault((day(at), kind), {"n": 0, "at": at, "why": {}})
            g["n"] += 1; g["at"] = max(g["at"], at)
            if reason:
                g["why"][reason] = g["why"].get(reason, 0) + 1
        for (d, kind), g in grp.items():
            if kind == "accepted":
                items.append({"at": g["at"], "kind": "sent", "text": f"Sent {plural(g['n'], 'paid order')} to TikTok. TikTok accepted all of them."})
            elif kind == "refunded":
                items.append({"at": g["at"], "kind": "kept", "text": f"Kept {plural(g['n'], 'refunded order')} out of TikTok, so your ads don't learn from sales that were returned."})
            else:
                why = max(g["why"], key=g["why"].get) if g["why"] else ""
                items.append({"at": g["at"], "kind": "problem", "text": f"TikTok did not accept {plural(g['n'], 'paid order')}" + (f": {why[:140]}" if why else ".")})
        for at, purchases, received, err in meta:
            n = int(purchases or 0)
            if not n:
                continue
            ok = not err and (received or 0) > 0
            items.append({"at": at, "kind": "sent" if ok else "problem",
                          "text": f"Sent {plural(n, 'paid order')} to Meta. Meta accepted them." if ok else f"Meta did not accept {plural(n, 'paid order')}: {str(err or 'no reason given')[:140]}"})
        for l in tt_l:
            items.append({"at": l.get("created_at") or 0, "kind": "built", "text": f"Built and published the TikTok campaign \"{l.get('name') or l['campaign_id']}\"."})
        for data, created in meta_l:
            try:
                nm = json.loads(data or "{}").get("name") or ""
                at = int(datetime.fromisoformat(str(created)).replace(tzinfo=timezone.utc).timestamp())
            except (ValueError, TypeError):
                continue
            items.append({"at": at, "kind": "built", "text": f"Built and published the Meta campaign \"{nm}\"." if nm else "Built and published a Meta campaign."})
        mgrp: dict = {}
        for kind, at in mails:                                          # emails sent to the client, one line per kind and day
            if kind in INTERNAL_MAILS or kind not in activity.EMAIL_TEXT:
                continue
            g = mgrp.setdefault((day(at), kind), {"n": 0, "at": at})
            g["n"] += 1; g["at"] = max(g["at"], at)
        for (d, kind), g in mgrp.items():
            what = activity.EMAIL_TEXT[kind]
            items.append({"at": g["at"], "kind": "email", "text": f"Emailed you: {what}" + (f" ({g['n']} emails)." if g["n"] > 1 else ".")})
        checked_now = bad[0] and time.time() - bad[0] < 3600
        still = [(b["adgroup"], b["text"]) for b in bad[1]] if checked_now else []
        for x in logged:
            kind, text = "problem" if x["kind"] in ("tt_problem", "tt_campaign") else "kept", x["text"]
            if x["kind"] == "tt_problem" and checked_now and not any(f'"{a}"' in text and t in text for a, t in still):
                kind, text = "kept", text.replace("TikTok shows", "TikTok showed", 1) + " It isn't showing that any more."      # fixed: no longer an alarm
            items.append({"at": x["at"], "kind": kind, "text": text})
        items.sort(key=lambda x: -x["at"])
        last24 = sum(1 for x in items if x["at"] >= time.time() - 86400)          # always the last 24 hours, whatever period is picked
        items = [x for x in items if x["at"] >= cutoff]
        in_p = lambda g: g["at"] >= cutoff
        counts = {
            "tiktok_accepted": sum(g["n"] for (d, k), g in grp.items() if k == "accepted" and in_p(g)),
            "meta_accepted": int(sum((r[1] or 0) for r in meta if not r[3] and (r[2] or 0) > 0 and r[0] >= cutoff)),
            "campaigns": len(tt_l) + len(meta_l),
            "emails": sum(g["n"] for g in mgrp.values() if in_p(g)),
            "kept_out": sum(g["n"] for (d, k), g in grp.items() if k == "refunded" and in_p(g)) + sum(1 for x in logged if x["kind"] == "merge" and x["at"] >= cutoff),
        }
        attention = []
        checked_at, problems = bad
        if checked_at and time.time() - checked_at < 3600:
            for b in problems:
                a = {"text": f"TikTok shows \"{b['adgroup']}\" ({b['campaign']}) as {b['text']}.", "billing": b["billing"], "campaign": b["campaign"],
                     "checked_at": int(checked_at)}
                if b["billing"] and bal_mail and bal_mail[0] >= time.time() - 86400:
                    a["emailed_at"] = bal_mail[0]
                attention.append(a)
        return {"items": items[:60], "counts": counts, "attention": attention, "now": int(time.time()), "last24": last24}

    @flask.get("/impact/<client_id>")
    def impact_view(client_id):
        """ProAds Impact: what Meta says, what ProAds sent, what changed (before vs after ProAds started)."""
        state.require_key(client_id)
        hit = state.ads_cache.get(("impact", client_id))
        if hit and time.time() - hit[0] < 6 * 3600 and not request.args.get("fresh"):
            return hit[1]
        now = datetime.now(timezone.utc)
        cfg = state.config(client_id)
        with state.lock:
            eng = state.engine(client_id)
            purchases = eng.store.purchases(client_id)
            refunded = {p.external_id: eng.store.refunded_amount(client_id, p.external_id) for p in purchases}
            since30 = now - timedelta(days=30)
            sent_meta = state.signals.sent_purchases_since(client_id, int(since30.timestamp()))
            keys = {k["key"]: k["share"] for k in state.signals.summary(client_id, 30)["match_keys"]}
            tt = state.store.db.execute("SELECT COUNT(DISTINCT event_id) FROM tiktok_delivered WHERE client_id=? AND status='accepted'"
                                        " AND sent_at>=? AND event_id NOT LIKE '%refund%'", (client_id, int(since30.timestamp()))).fetchone()[0]
            has_tt = state.store.db.execute("SELECT 1 FROM tiktok_pixels WHERE client_id=? LIMIT 1", (client_id,)).fetchone()
            started = impact_started_at(client_id)
            db = state.store.db
            m0 = db.execute("SELECT MIN(at) FROM capi_log WHERE client_id=? AND mode='live' AND COALESCE(received,0)>0 AND error IS NULL",
                            (client_id,)).fetchone()[0]
            t0 = db.execute("SELECT MIN(sent_at) FROM tiktok_delivered WHERE client_id=? AND status='accepted'", (client_id,)).fetchone()[0]
        ref = lambda p: refunded.get(p.external_id, 0.0)
        ts = lambda x: datetime.fromtimestamp(x, timezone.utc) if x else None
        out = {"currency": cfg.get("currency", "AED"), "as_of": int(now.timestamp()),
               "coverage": impact.coverage(purchases, ref, since30, sent_meta, keys, tt if has_tt else None, ts(m0), ts(t0))}
        meta = cfg.get("meta") or {}                     # the same Pixel and token the sales are sent with
        if meta.get("dataset_id") and meta.get("access_token"):
            out["meta"] = impact.meta_quality(state.ads_http, meta["access_token"], meta["dataset_id"], meta_ads.settings()["version"])
        else:
            out["meta"] = {"error": "Connect your Meta Pixel to see Meta's own figures."}
        if started:
            days = min(impact.WINDOW_DAYS, (now.date() - started.date()).days)
            sb = sa = None
            if days >= impact.MIN_AFTER_DAYS:
                d0 = started.date()
                b0, b1 = (d0 - timedelta(days=days)).isoformat(), (d0 - timedelta(days=1)).isoformat()
                a0, a1 = d0.isoformat(), (d0 + timedelta(days=days - 1)).isoformat()
                parts = [(meta_spend(client_id, b0, b1), meta_spend(client_id, a0, a1)),
                         (tiktok_spend(client_id, b0, b1), tiktok_spend(client_id, a0, a1))]
                got = [(b, a) for b, a in parts if b is not None and a is not None]
                if got:
                    sb, sa = sum(b for b, _ in got), sum(a for _, a in got)
            out["change"] = impact.before_after(purchases, ref, started, now, sb, sa)
        else:
            out["change"] = {"ready": False, "not_started": True}
        state.ads_cache[("impact", client_id)] = (time.time(), out)
        return out

    # ---------------- Follow-ups (Premium): recover checkouts, ask for reviews, win buyers back ----------------
    PHONE_CC = {"AED": "971", "SAR": "966", "QAR": "974", "KWD": "965", "BHD": "973", "OMR": "968", "EGP": "20", "JOD": "962",
                "THB": "66", "USD": "1", "GBP": "44", "INR": "91", "MAD": "212", "TRY": "90"}

    def followups_premium(client_id: str) -> bool:
        return is_admin(client_id) or bool(state.accounts.session_viewer(request.headers.get("X-API-Key", ""))) \
            or state.billing.tier(client_id) == "premium"

    @flask.get("/followups/<client_id>")
    def followups_view(client_id):
        """Who to message today, with one-tap WhatsApp links, and how many came back. Without Premium: counts only."""
        state.require_key(client_id)
        cfg = state.config(client_id)
        with state.lock:
            eng = state.engine(client_id)
            purchases = eng.store.purchases(client_id)
            refunded = {p.external_id: eng.store.refunded_amount(client_id, p.external_id) for p in purchases}
            out = state.followups.build(client_id, purchases, lambda p: refunded.get(p.external_id, 0.0),
                                        cfg.get("name") or "our shop", PHONE_CC.get(cfg.get("currency", "AED").upper(), "971"))
        out["currency"] = cfg.get("currency", "AED")
        out["premium"] = followups_premium(client_id)
        out["webhook_url"] = f"{public_base()}/webhooks/shopify/{client_id}"
        if not out["premium"]:                           # no names or links without Premium, just what's waiting
            out["lists"] = {k: [] for k in out["lists"]}
        return out

    @flask.post("/followups/<client_id>/mark")
    def followups_mark(client_id):
        """{"kind": "checkout"|"review"|"winback", "ref": "...", "action": "sent"|"dismissed"}"""
        state.require_key(client_id)
        require_premium(client_id, "Follow-ups")
        b = request.get_json(silent=True) or {}
        try:
            with state.lock:
                state.followups.mark(client_id, str(b.get("kind")), str(b.get("ref") or "")[:80], str(b.get("action")))
        except ValueError as e:
            abort(400, str(e))
        return {"ok": True}

    @flask.post("/followups/<client_id>/settings")
    def followups_settings(client_id):
        state.require_key(client_id)
        require_premium(client_id, "Follow-ups")
        try:
            with state.lock:
                return state.followups.save_settings(client_id, request.get_json(silent=True) or {})
        except (TypeError, ValueError) as e:
            abort(400, str(e) if str(e) else "check the settings")

    # ---------------- Morning summary email ----------------
    def digest_for(client_id: str, today) -> Optional[tuple[str, str, str]]:
        cfg = state.config(client_id)
        cur = cfg.get("currency", "AED")
        tz = cfg.get("timezone") or "Asia/Dubai"
        with state.lock:
            eng = state.engine(client_id)
            purchases = eng.store.purchases(client_id)
            refunded = {p.external_id: eng.store.refunded_amount(client_id, p.external_id) for p in purchases}
        d = digest.build(purchases, lambda p: refunded.get(p.external_id, 0.0), today, tz)
        if not d["week_orders"] and not d["orders"]:
            return None                                  # nothing sold in a week: no email
        spend = None
        parts = [x for x in (meta_spend(client_id, d["day"], d["day"]), tiktok_spend(client_id, d["day"], d["day"])) if x is not None]
        if parts:
            spend = sum(parts)
        waiting = None
        if is_admin(client_id) or state.billing.tier(client_id) == "premium":
            try:
                with state.lock:
                    st = state.followups.build(client_id, purchases, lambda p: refunded.get(p.external_id, 0.0),
                                               cfg.get("name") or "our shop", PHONE_CC.get(cur.upper(), "971"))["stats"]
                waiting = {k: st[k]["waiting"] for k in followups.TYPES}
            except Exception:
                log.exception("follow-ups for the summary of %s", client_id)
        leak = None
        try:
            al = health_alerts(client_id)                     # a tracking or no-sales alert comes before money leaks
            if al:
                leak = {"title": al[0]["text"].rstrip(".") + ". " + al[0]["fix"].rstrip(".")}
            else:
                lk = leaks_for(client_id).get("leaks") or []
                leak = lk[0] if lk else None
        except Exception:
            pass
        return digest.render(cfg.get("name") or client_id, cur, d, spend, waiting, leak, f"{public_base()}/app#/home")

    def digest_all() -> None:
        if not mailer.available():
            return
        with state.lock:
            ids = sorted(set(state.clients) | {r[0] for r in state.store.db.execute("SELECT client_id FROM accounts")})
        for cid in ids:
            try:
                acct = state.accounts.get(cid)
                email = (acct or {}).get("email") or state.config(cid).get("email")
                if not email or not state.known(cid):
                    continue
                with state.lock:
                    ds = state.digests.get(cid)
                today, hour = digest.local_day(state.config(cid).get("timezone") or "Asia/Dubai")
                if not ds["enabled"] or ds["last_sent"] == today.isoformat() or hour < digest.SEND_HOUR:
                    continue
                with state.lock:
                    state.digests.set(cid, last_sent=today.isoformat())     # once a day even if sending fails
                made = digest_for(cid, today)
                if made:
                    mailer.send(email, *made)
            except Exception:
                log.exception("morning summary failed for %s", cid)
    state.digest_all = digest_all

    def trial_mail_all() -> None:
        """Ad-test reminder emails: a day before the end, at the end, and 3 days after (no paid plan only)."""
        if not mailer.available():
            return
        base = os.environ.get("PROADS_PUBLIC_URL", "").strip().rstrip("/") or "https://proads.procap.dev"
        with state.lock:
            rows = state.store.db.execute("SELECT client_id FROM billing WHERE ads_trial_started IS NOT NULL").fetchall()
        for (cid,) in rows:
            try:
                if is_admin(cid):
                    continue
                with state.lock:
                    acc = state.billing.ads_access(cid)
                    kind = trial_mail.due(acc)
                    if not kind or state.trial_mails.sent(cid, kind, acc["trial_ends"]):
                        continue
                acct = state.accounts.get(cid)
                email = (acct or {}).get("email") or state.config(cid).get("email")
                if not email:
                    continue
                name = state.config(cid).get("name") or (acct or {}).get("business") or cid
                ends_txt = datetime.fromtimestamp(acc["trial_ends"], ZoneInfo(state.config(cid).get("timezone") or "Asia/Dubai")).strftime("%d %b %Y, %H:%M")
                ok, why = mailer.send_checked(email, *trial_mail.render(kind, name, plan_prices(), f"{billing.fee_percent():g}%", base, ends=ends_txt))
                if ok:                                          # marked only once it really went, so a failure is retried
                    if admin_inbox():
                        mailer.send_checked(admin_inbox(), f"[Copy] {name}: ad-test {kind} reminder", f"Sent to {email}", None)
                    with state.lock:
                        state.trial_mails.mark(cid, kind, acc["trial_ends"])
                    log.info("sent ad-test %s email to %s", kind, cid)
                else:
                    log.warning("ad-test %s email to %s not sent: %s", kind, cid, why)
            except Exception:
                log.exception("ad-test email failed for %s", cid)
    state.trial_mail_all = trial_mail_all

    # ---------------- automatic client emails: orders, weekly report, campaign live/paused, plan renewal ----------------
    def mail_base() -> str:
        return os.environ.get("PROADS_PUBLIC_URL", "").strip().rstrip("/") or "https://proads.procap.dev"

    def client_address(cid: str):
        """(email, business name) to write to, or None."""
        with state.lock:                                  # called from background threads: one database user at a time
            acct = state.accounts.get(cid)
            cfg = state.config(cid)
        email = (acct or {}).get("email") or cfg.get("email")
        if not email:
            return None
        return email, cfg.get("name") or (acct or {}).get("business") or cid

    def admin_inbox() -> Optional[str]:
        """Where ProAds' own sale emails go: PROADS_NOTIFY_EMAIL, else the sending mailbox (SMTP_USER)."""
        a = (os.environ.get("PROADS_NOTIFY_EMAIL") or os.environ.get("SMTP_USER") or "").strip()
        return a if "@" in a else None

    def admin_note(subject: str, lines: list, to_admin_only: bool = True) -> None:
        """An email to the ProAds inbox about anything that happens (sign-ups, connections, news, copies of client emails).
        Runs in the background and never raises."""
        def run():
            try:
                to = admin_inbox()
                if to and mailer.available():
                    mailer.send_checked(to, "[ProAds] " + subject, "\n".join(lines), "".join(
                        f'<p style="margin:0 0 10px">{html.escape(str(x))}</p>' for x in lines))
            except Exception:
                log.exception("admin email failed")
        threading.Thread(target=run, daemon=True, name="admin-note").start()

    def mail_bg(cid: str, kind: str, data: dict) -> None:
        """Send one client email in the background (never slows the page or fails it)."""
        def run():
            try:
                deliver_client_mail(cid, kind, data)
            except Exception:
                log.exception("%s email failed for %s", kind, cid)
        threading.Thread(target=run, daemon=True, name="client-mail").start()

    def news_to_clients(post: dict) -> None:
        """A published article goes to every client once."""
        def run():
            try:
                data = {"title": post["title"], "summary": post.get("summary", ""), "url": f"{public_base()}/news/{post['slug']}"}
                for cid in mail_client_ids():
                    if not is_admin(cid) and state.known(cid):
                        with state.lock:
                            done = state.client_mails.sent(cid, "news", str(post["id"]))
                        if not done and deliver_client_mail(cid, "news", data):
                            with state.lock:
                                state.client_mails.mark(cid, "news", str(post["id"]))
            except Exception:
                log.exception("news email failed")
        threading.Thread(target=run, daemon=True, name="news-mail").start()

    def deliver_client_mail(cid: str, kind: str, data: dict) -> bool:
        if not mailer.available():
            return False
        with state.lock:
            known = state.known(cid)
        if not known:
            return False
        if is_admin(cid):                  # ProAds' own account: only its new-sale emails, to the ProAds inbox
            who = (admin_inbox(), "ProAds") if kind == "orders" and admin_inbox() else None
        else:
            who = client_address(cid)
        if not who:
            return False
        subject, text, page = client_mail.render(kind, who[1], data, mail_base())
        ok, why = mailer.send_checked(who[0], subject, text, page)
        if not ok:
            log.warning("%s email to %s not sent: %s", kind, cid, why)
        elif not is_admin(cid) and admin_inbox():                 # ProAds gets a copy of everything its clients are emailed
            mailer.send_checked(admin_inbox(), f"[Copy] {subject}", f"Sent to {who[0]}\n\n" + text, page)
        return ok

    state.deliver_client_mail = deliver_client_mail

    def notify_campaign(cid: str, name: str, platform: str, status: str, reason: str = "") -> None:
        """Email the client when a campaign goes live or is paused (in the background, never slows the button)."""
        kind = "live" if status == "ACTIVE" else "paused"
        data = {"campaign": name, "platform": platform, "reason": reason}

        def run():
            try:
                deliver_client_mail(cid, kind, data)
            except Exception:
                log.exception("campaign email failed for %s", cid)
        threading.Thread(target=run, daemon=True, name="campaign-mail").start()

    def mail_client_ids() -> list:
        with state.lock:
            return sorted(set(state.clients) | {r[0] for r in state.store.db.execute("SELECT client_id FROM accounts")})

    def order_origin(p) -> str:
        if p.gclid and not (p.ttclid or p.fbclid):
            return "Google ad"
        if p.ttclid:
            return "TikTok ad"
        if p.fbclid:
            return "Facebook / Instagram ad"
        u = (p.utm_source or "").lower()
        names = {"tiktok": "TikTok", "instagram": "Instagram", "ig": "Instagram", "facebook": "Facebook", "fb": "Facebook",
                 "whatsapp": "WhatsApp", "google": "Google", "snapchat": "Snapchat"}
        return names.get(u, u.title()) or "Direct / unknown"

    def order_mails_all() -> None:
        """New paid orders of the last 24 hours, one email per client per cycle (every ~10 minutes at most)."""
        if not mailer.available():
            return
        with state.lock:
            installed = state.client_mails.installed_at()
        now = time.time()
        for cid in mail_client_ids():
            try:
                if not state.known(cid):
                    continue
                fresh = []
                with state.lock:
                    eng = state.engine(cid)
                    for p in eng.store.purchases(cid):
                        occurred = p.occurred_at if p.occurred_at.tzinfo else p.occurred_at.replace(tzinfo=timezone.utc)
                        t = occurred.timestamp()
                        if t < installed or now - t > 24 * 3600 or state.client_mails.sent(cid, "order", p.external_id):
                            continue
                        kept = p.amount - eng.store.refunded_amount(cid, p.external_id)
                        if kept <= 0.005:
                            continue
                        fresh.append({"ref": p.external_id, "order": str(p.external_id)[-8:], "amount": round(kept, 2),
                                      "from": order_origin(p)})
                if not fresh:
                    continue
                cur = state.config(cid).get("currency", "AED")
                if deliver_client_mail(cid, "orders", {"currency": cur, "orders": fresh}):
                    with state.lock:
                        for o in fresh:
                            state.client_mails.mark(cid, "order", o["ref"])
                    log.info("emailed %d new order(s) to %s", len(fresh), cid)
            except Exception:
                log.exception("order email failed for %s", cid)
    state.order_mails_all = order_mails_all

    def weekly_mails_all() -> None:
        """Monday morning in the client's time: last week's paid orders, money kept and ad spend."""
        if not mailer.available():
            return
        for cid in mail_client_ids():
            try:
                if is_admin(cid) or not state.known(cid):
                    continue
                cfg = state.config(cid)
                today, hour = digest.local_day(cfg.get("timezone") or "Asia/Dubai")
                if today.weekday() != 0 or hour < 9:
                    continue
                ref = today.isoformat()
                with state.lock:
                    if state.client_mails.sent(cid, "weekly", ref):
                        continue
                start, end = today - timedelta(days=7), today - timedelta(days=1)
                orders, kept, refunds = 0, 0.0, 0.0
                with state.lock:
                    eng = state.engine(cid)
                    for p in eng.store.purchases(cid):
                        if not (start <= p.occurred_at.date() <= end):
                            continue
                        r = min(eng.store.refunded_amount(cid, p.external_id), p.amount)
                        refunds += r
                        if p.amount - r > 0.005:
                            orders += 1
                            kept += p.amount - r
                    has_campaigns = bool(state.launches.list(cid))
                parts = [x for x in (meta_spend(cid, start.isoformat(), end.isoformat()),
                                     tiktok_spend(cid, start.isoformat(), end.isoformat())) if x is not None]
                spend = round(sum(parts), 2) if parts else None
                if not orders and not spend and not has_campaigns:
                    continue
                cur = cfg.get("currency", "AED")
                spend_cur = ads_currency(cid)
                data = {"currency": cur, "orders": orders, "kept": round(kept, 2), "refunds": round(refunds, 2),
                        "spend": spend, "spend_currency": spend_cur,
                        "cost_per_order": round(spend / orders, 2) if spend and orders and spend_cur.upper() == cur.upper() else None,
                        "from": start.strftime("%d %b"), "to": end.strftime("%d %b")}
                if deliver_client_mail(cid, "weekly", data):
                    with state.lock:
                        state.client_mails.mark(cid, "weekly", ref)
                    log.info("sent weekly report to %s", cid)
            except Exception:
                log.exception("weekly report failed for %s", cid)
    state.weekly_mails_all = weekly_mails_all

    def plan_mails_all() -> None:
        """Paid plans: one reminder about 3 days before the plan renews (or ends, if it was cancelled)."""
        if not mailer.available():
            return
        with state.lock:
            ids = [r[0] for r in state.store.db.execute("SELECT client_id FROM billing")]
        now = time.time()
        for cid in ids:
            try:
                if is_admin(cid) or not state.known(cid):
                    continue
                with state.lock:
                    b = state.billing.get(cid) or {}
                    tier = state.billing.tier(cid)
                end = b.get("period_end")
                if b.get("status") not in billing.ACTIVE or not end:
                    continue
                days = (float(end) - now) / 86400
                if not 1 < days <= 3:
                    continue
                with state.lock:
                    if state.client_mails.sent(cid, "renews", end):
                        continue
                tz = ZoneInfo(state.config(cid).get("timezone") or "Asia/Dubai")
                data = {"plan": str(tier or "pro").title(), "days_left": max(1, round(days)),
                        "ends": datetime.fromtimestamp(float(end), tz).strftime("%d %b %Y"),
                        "cancels": bool(b.get("cancel_at_period_end"))}
                if deliver_client_mail(cid, "renews", data):
                    with state.lock:
                        state.client_mails.mark(cid, "renews", end)
                    log.info("sent plan reminder to %s", cid)
            except Exception:
                log.exception("plan reminder failed for %s", cid)
    state.plan_mails_all = plan_mails_all

    def comeback_mails_all() -> None:
        """Sign-ups that haven't finished setting up (store, ad account, first campaign): a reminder after 1, 3 and 7 days."""
        if not mailer.available():
            return
        with state.lock:
            rows = state.store.db.execute("SELECT client_id, created_at FROM accounts WHERE created_at >= datetime('now', '-14 days')").fetchall()
        now = time.time()
        for cid, created in rows:
            try:
                if is_admin(cid) or not state.known(cid):
                    continue
                age = (now - datetime.strptime(created, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()) / 86400
                with state.lock:
                    db = state.store.db
                    def has(sql):
                        try:
                            return bool(db.execute(sql, (cid,)).fetchone())
                        except Exception:
                            return False
                    store_ok = has("SELECT 1 FROM shopify_shops WHERE client_id=?") or has("SELECT 1 FROM payments WHERE client_id=? AND kind='purchase'")
                    ads_ok = has("SELECT 1 FROM tiktok_ads_links WHERE client_id=?") or has("SELECT 1 FROM meta_connections WHERE client_id=?")
                    camp_ok = has("SELECT 1 FROM ad_launches WHERE client_id=?") or has("SELECT 1 FROM tiktok_launches WHERE client_id=?")
                    paid = state.billing.ads_access(cid)["plan"]
                    step = client_mail.next_step(store_ok, ads_ok, camp_ok)
                    kind = client_mail.comeback_due(age, step, paid)
                    if not kind or state.client_mails.sent(cid, "comeback", kind) or state.client_mails.sent(cid, "comeback_stop", "1"):
                        continue
                if deliver_client_mail(cid, kind, {"step": step}):
                    with state.lock:
                        state.client_mails.mark(cid, "comeback", kind)
                    log.info("sent %s email to %s (next step: %s)", kind, cid, step)
            except Exception:
                log.exception("come-back email failed for %s", cid)
    state.comeback_mails_all = comeback_mails_all

    NEWS_TOPICS = (
        "Why only real paid orders should train your TikTok and Meta ads",
        "How refunds and unpaid orders confuse ad algorithms",
        "Why one campaign with enough budget learns faster than many small ones",
        "How to read ad spend against paid orders, not clicks",
        "What a good product page needs before you spend on ads",
        "How to stop paying to show ads to people who already bought",
        "Cash on delivery and ad tracking: what to watch for",
        "How to test new ad videos without breaking what works",
        "Why creative variety matters more than audience tricks",
        "A simple weekly routine to review your ads in 15 minutes",
        "Free delivery, price and payment options: what to say in the first seconds of an ad",
        "How to know when to scale a campaign and when to wait",
    )

    def news_auto(test: bool = False):
        """ProAds News on Tuesday and Friday after 10:00 Dubai time: the AI writes one article and publishes it
        (PROADS_NEWS_AUTO=draft saves it unpublished for a check instead, =off stops it)."""
        mode = "draft" if test else os.environ.get("PROADS_NEWS_AUTO", "on").strip().lower()
        if mode in ("off", "0", "no"):
            return
        now = datetime.now(ZoneInfo("Asia/Dubai"))
        if not test and (now.weekday() not in (1, 4) or now.hour < 10):
            return
        ref = now.strftime("%Y-%m-%d")
        with state.lock:
            if not test and state.client_mails.sent("*", "news_auto", ref):
                return
            titles = [p["title"] for p in state.news.list(published_only=False, limit=40)]
            n = len(titles)
        ai = state.ai or MetaAI()
        if not ai.available:
            if test:
                raise RuntimeError("No AI is set up on the server.")
            return
        topic = NEWS_TOPICS[n % len(NEWS_TOPICS)]
        try:
            reply = ai.chat("campaign_builder", [
                {"role": "developer", "content": "You write short, useful news-style articles for ProAds (ads software by EzDevSoft, UAE) "
                 "that help small online businesses with TikTok, Meta and Google ads and tracking. Plain English, short sentences, "
                 "no hype. NEVER invent statistics, prices, quotes, customer names or results; if a number is needed, describe it "
                 "in words or say it varies. Only state platform rules you are sure of. End with one practical takeaway. "
                 "Format: '## ' headings, '- ' bullets, **bold**. 400-700 words. Do not repeat these existing titles: " + "; ".join(titles[:15]) +
                 ". Reply only with JSON {\"title\": str (max 90 chars), \"summary\": str (max 170 chars), \"body\": str}."},
                {"role": "user", "content": topic}], max_completion_tokens=4000)
            t = reply.text
            j = json.loads(t[t.find("{"):t.rfind("}") + 1])
            with state.lock:
                post = state.news.save(str(j["title"])[:110], str(j.get("summary", ""))[:200], str(j["body"]), "ProAds team", mode != "draft")
                if not test:
                    state.client_mails.mark("*", "news_auto", ref)
            log.info("ProAds News: wrote '%s' (%s)", str(j["title"])[:60], "draft" if mode == "draft" else "published")
            admin_note(("News draft saved: " if mode == "draft" else "News published: ") + str(j["title"])[:90],
                       [str(j.get("summary", "")), public_base() + "/news"])
            if mode != "draft":
                news_to_clients(post)
            return post
        except Exception as e:
            log.warning("ProAds News auto-write failed: %s", e)
            if test:
                raise
    state.news_auto = news_auto

    def mail_once(cid: str, kind: str, ref: str, data: dict) -> bool:
        """Send one client email unless this (kind, ref) already went out. Marked only once it really went."""
        with state.lock:
            if state.client_mails.sent(cid, kind, ref):
                return False
        if deliver_client_mail(cid, kind, data):
            with state.lock:
                state.client_mails.mark(cid, kind, ref)
            log.info("sent %s email to %s", kind, cid)
            return True
        return False

    def send_receipt(inv: dict) -> None:
        """Our own receipt for every paid Stripe invoice, to the email on the invoice (client account or not)."""
        email = inv.get("customer_email") or ""
        if "@" not in email or not mailer.available():
            return
        with state.lock:
            cid = state.billing.by_customer(inv.get("customer") or "") or "*receipt"
            if state.client_mails.sent(cid, "receipt", inv["id"]):
                return
        lines = ((inv.get("lines") or {}).get("data") or [])
        when = datetime.fromtimestamp(int((inv.get("status_transitions") or {}).get("paid_at") or inv.get("created") or time.time()),
                                      ZoneInfo("Asia/Dubai")).strftime("%d %b %Y")
        data = {"amount": inv["amount_paid"] / 100, "currency": (inv.get("currency") or "aed").upper(),
                "number": inv.get("number") or "", "what": (lines[0].get("description") if lines else "") or "ProAds plan",
                "date": when, "url": inv.get("hosted_invoice_url") or mail_base() + "/app#/billing", "pdf": inv.get("invoice_pdf") or ""}
        who = (client_address(cid) or (None, ""))[1] if not cid.startswith("*") else ""
        name = who or inv.get("customer_name") or "ProAds"
        subject, text, page = client_mail.render("receipt", name, data, mail_base())
        ok, why = mailer.send_checked(email, subject, text, page)
        copy = admin_inbox()
        if ok and copy and copy.lower() != email.lower():      # a copy for ProAds
            mailer.send_checked(copy, f"[Copy] {subject} · {email}", text, page)
        if ok:
            with state.lock:
                state.client_mails.mark(cid, "receipt", inv["id"])
            log.info("receipt %s emailed", inv.get("number") or inv["id"])
        else:
            log.warning("receipt %s not sent: %s", inv["id"], why)

    @flask.post("/admin/<admin_id>/comeback-stop")
    def admin_comeback_stop(admin_id):
        """A sign-up asked to stop the set-up reminder emails: none are sent to them again."""
        require_admin(admin_id)
        cid = str((request.get_json(silent=True) or {}).get("client_id") or "").strip()
        if not cid or not state.known(cid):
            abort(404, "Unknown business")
        with state.lock:
            state.client_mails.mark(cid, "comeback_stop", "1")
        return jsonify({"ok": True})

    @flask.post("/admin/<admin_id>/resend-receipt")
    def admin_resend_receipt(admin_id):
        """Email the receipt for one Stripe invoice again (in_... id), e.g. for a payment made before receipts existed."""
        require_admin(admin_id)
        key = str((request.get_json(silent=True) or {}).get("invoice") or "").strip()
        if not billing.available():
            abort(400, "Stripe is not set up")
        st = billing.Stripe(state.stripe_http)
        if key.startswith("in_"):
            inv = st.get(f"invoices/{key}")
        elif "@" in key:
            cust = (st.get("customers", {"email": key, "limit": 1}).get("data") or [None])[0]
            inv = cust and (st.get("invoices", {"customer": cust["id"], "status": "paid", "limit": 1}).get("data") or [None])[0]
            if not inv:
                abort(404, "No paid invoice for that email in Stripe")
        else:
            abort(400, "Enter the client's email or a Stripe invoice id (in_...)")
        inv_id = inv["id"]
        if not inv.get("customer_email") and "@" in key:
            inv["customer_email"] = key
        with state.lock:
            cid = state.billing.by_customer(inv.get("customer") or "") or "*receipt"
            state.store.db.execute("DELETE FROM client_mails WHERE client_id=? AND kind='receipt' AND ref=?", (cid, inv_id))
            state.store.db.commit()
        send_receipt(inv)
        with state.lock:
            ok = state.client_mails.sent(cid, "receipt", inv_id)
        if not ok:
            abort(502, "Receipt not sent: see the email test above for the reason")
        return {"sent_to": inv.get("customer_email"), "number": inv.get("number")}

    def billing_mails(event: dict, cid: Optional[str]) -> None:
        """Subscription emails from Stripe: plan started, payment failed, plan ended."""
        try:
            etype = event.get("type", "")
            obj = (event.get("data") or {}).get("object") or {}
            if etype in ("invoice.payment_failed", "customer.subscription.created", "customer.subscription.deleted", "charge.refunded"):
                who = cid
                if not who and obj.get("customer"):
                    with state.lock:
                        who = state.billing.by_customer(obj.get("customer") or "")
                admin_note({"invoice.payment_failed": "Payment failed", "customer.subscription.created": "New subscription",
                            "customer.subscription.deleted": "Subscription ended", "charge.refunded": "Refund"}[etype] + f": {who or obj.get('customer', '')}",
                           [f"Account: {who or '-'}", f"Stripe customer: {obj.get('customer', '')}"])
            if etype == "invoice.payment_failed":
                with state.lock:
                    cid = state.billing.by_customer(obj.get("customer") or "")
                if cid and obj.get("id"):
                    amt = obj.get("amount_due")
                    mail_once(cid, "payment_failed", obj["id"], {"amount": amt / 100 if isinstance(amt, (int, float)) and amt else None,
                                                                "currency": (obj.get("currency") or "").upper()})
            elif etype == "invoice.paid" and obj.get("id") and (obj.get("amount_paid") or 0) > 0:
                send_receipt(obj)
            elif etype == "checkout.session.completed" and obj.get("mode") == "subscription" and cid:
                with state.lock:
                    tier = state.billing.tier(cid)
                mail_once(cid, "plan_started", obj.get("subscription") or obj.get("id") or "", {"plan": str(tier or "pro").title()})
            elif etype == "customer.subscription.deleted" and cid:
                mail_once(cid, "plan_ended", obj.get("id") or "", {})
        except Exception:
            log.exception("billing email failed")

    state.billing_mails = billing_mails

    BILLING_EVENTS = ("checkout.session.completed", "customer.subscription.created", "customer.subscription.updated",
                      "customer.subscription.deleted", "invoice.created", "invoice.paid", "invoice.payment_failed",
                      "charge.refunded", "charge.dispute.closed")
    billing_watch = {"events_ok": False, "events_tried": 0.0, "receipts_at": 0.0}

    def billing_auto() -> None:
        """Keeps billing emails automatic: (1) makes sure Stripe sends ProAds every event it needs, (2) every 10 minutes
        emails a receipt for any invoice paid in the last 2 days that has none yet (if a webhook was missed)."""
        if not billing.available() or not mailer.available():
            return
        now = time.time()
        st = billing.Stripe(state.stripe_http)
        if not billing_watch["events_ok"] and now - billing_watch["events_tried"] > 6 * 3600:
            billing_watch["events_tried"] = now
            try:
                for ep in st.get("webhook_endpoints", {"limit": 100}).get("data") or []:
                    if "/webhooks/proads-billing" not in (ep.get("url") or ""):
                        continue
                    have = set(ep.get("enabled_events") or [])
                    if "*" not in have and not set(BILLING_EVENTS) <= have:
                        st.post(f"webhook_endpoints/{ep['id']}", {"enabled_events[]": sorted(have | set(BILLING_EVENTS))})
                        log.info("Stripe webhook %s: added %s", ep["id"], ", ".join(sorted(set(BILLING_EVENTS) - have)))
                    billing_watch["events_ok"] = True
            except Exception as e:
                log.warning("could not check the Stripe webhook events: %s", e)
        if now - billing_watch["receipts_at"] < 90:
            return
        billing_watch["receipts_at"] = now
        try:
            for inv in st.get("invoices", {"status": "paid", "limit": 50, "created[gte]": int(now - 2 * 86400)}).get("data") or []:
                if (inv.get("amount_paid") or 0) > 0:
                    send_receipt(inv)
        except Exception as e:
            log.warning("receipt check failed: %s", e)
    state.billing_auto = billing_auto
    tt_watch_seen: dict = {}

    def tiktok_watch_all() -> None:
        """TikTok alert emails (low balance, learning off / on / done): each connected ad account checked every 15 minutes.
        What ProAds sees is recorded for the Home feed even when email is not set up."""
        with state.lock:
            installed = state.client_mails.installed_at("tt_watch")
            ids = state.tiktok_ads.all()
        now = time.time()
        for cid in ids:
            try:
                if is_admin(cid) or not state.known(cid) or now - tt_watch_seen.get(cid, 0) < 900:
                    continue
                tt_watch_seen[cid] = now
                with state.lock:
                    row = state.tiktok_ads.get(cid)
                if not row or not row["advertiser_id"]:
                    continue
                groups = tiktok_api.adgroups(tt_http(), tt_token(cid, row), row["advertiser_id"])
                with state.lock:
                    accepted = state.store.db.execute(
                        "SELECT COUNT(*) FROM tiktok_delivered WHERE client_id=? AND status='accepted' AND event_id NOT LIKE '%refund%'"
                        " AND sent_at>=?", (cid, int(now - 7 * 86400))).fetchone()[0]
                today = digest.local_day(state.config(cid).get("timezone") or "Asia/Dubai")[0].isoformat()
                bad = ads_watch.problems(groups)
                with state.lock:
                    state.ads_cache[("ttgroups", cid)] = (now, bad)
                    for b in bad:                         # one line per ad group, per kind of problem, per day
                        state.activity.log(cid, "tt_problem", f"TikTok shows the ad group \"{b['adgroup']}\" ({b['campaign']}) as {b['text']}.",
                                           f"{b['id']}:{b['text']}:{today}")
                if not mailer.available():
                    continue
                done = set()
                for kind, ref, data in ads_watch.due(groups, accepted, installed, today):
                    if kind in done:                      # one email per kind per check; the other ad groups are marked too
                        with state.lock:
                            state.client_mails.mark(cid, kind, ref)
                        continue
                    if mail_once(cid, kind, ref, data):
                        done.add(kind)
            except Exception as e:
                log.warning("TikTok alert check for %s failed: %s", cid, e)
    state.tiktok_watch_all = tiktok_watch_all

    def tiktok_campaigns_all() -> None:
        """Emails for every TikTok campaign, whoever made it: a new campaign (name and ID), and a campaign switched on or off.
        The first look only records what exists, so nothing old is announced."""
        if not mailer.available():
            return
        with state.lock:
            state.store.db.execute("CREATE TABLE IF NOT EXISTS tiktok_camp_state (client_id TEXT NOT NULL, campaign_id TEXT NOT NULL,"
                                   " name TEXT, on_flag INTEGER NOT NULL, PRIMARY KEY (client_id, campaign_id))")
            installed = state.client_mails.installed_at("tt_camps")
            ids = state.tiktok_ads.all()
        for cid in ids:
            try:
                if is_admin(cid) or not state.known(cid):
                    continue
                with state.lock:
                    row = state.tiktok_ads.get(cid)
                if not row or not row["advertiser_id"]:
                    continue
                camps = tiktok_api.campaigns(tt_http(), tt_token(cid, row), row["advertiser_id"])
                with state.lock:
                    seen = {r[0]: r[1] for r in state.store.db.execute(
                        "SELECT campaign_id, on_flag FROM tiktok_camp_state WHERE client_id=?", (cid,)).fetchall()}
                with state.lock:
                    first = not state.client_mails.sent(cid, "camp_baseline", "1")
                    if first:
                        state.client_mails.mark(cid, "camp_baseline", "1")
                for c in camps:
                    if not c["id"] or c["name"].startswith("promote_"):
                        continue
                    data = {"campaign": c["name"] or c["id"], "platform": "TikTok", "id": c["id"]}
                    if c["id"] not in seen:
                        made = ad_created(c.get("created"))
                        if not first and (made is None or made >= installed - 3600):
                            data["new"] = True
                            if c["on"]:
                                mail_once(cid, "live", "new-" + c["id"], data)
                            else:
                                mail_once(cid, "paused", "new-" + c["id"], {**data, "new": True})
                    elif bool(seen[c["id"]]) != c["on"]:
                        mail_once(cid, "live" if c["on"] else "paused", f"{c['id']}-{int(time.time())}", data)
                    with state.lock:
                        state.store.db.execute("INSERT INTO tiktok_camp_state VALUES (?,?,?,?) ON CONFLICT(client_id, campaign_id)"
                                               " DO UPDATE SET name=excluded.name, on_flag=excluded.on_flag",
                                               (cid, c["id"], c["name"], 1 if c["on"] else 0))
                        state.store.db.commit()
            except Exception as e:
                log.warning("TikTok campaign check for %s failed: %s", cid, e)
    state.tiktok_campaigns_all = tiktok_campaigns_all

    def ad_created(s):
        try:
            return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            return None

    @flask.get("/digest/<client_id>")
    def digest_view(client_id):
        """The switch, plus a preview of today's email (?preview=1)."""
        state.require_key(client_id)
        with state.lock:
            out = {**state.digests.get(client_id), "email_on": mailer.available()}
        if request.args.get("preview"):
            made = digest_for(client_id, digest.local_day(state.config(client_id).get("timezone") or "Asia/Dubai")[0])
            out["preview"] = {"subject": made[0], "text": made[1]} if made else None
        return out

    @flask.post("/digest/<client_id>")
    def digest_switch(client_id):
        state.require_key(client_id)
        on = (request.get_json(silent=True) or {}).get("enabled")
        if not isinstance(on, bool):
            abort(400, "send {\"enabled\": true or false}")
        with state.lock:
            return state.digests.set(client_id, enabled=on)

    # ---------------- Auto buyer audiences in Meta (Premium) ----------------
    def run_audience_sync(client_id: str) -> dict:
        s = state.ads_settings(client_id, is_admin(client_id))
        if not s or not s.get("ad_account"):
            return {"ok": False, "error": "Connect Facebook and choose an ad account first (Connect)."}
        cfg = state.config(client_id)
        with state.lock:
            rows = audiences.buyers(state.store, client_id)
            row = state.audience_sync.get(client_id) or {}
        country = row.get("country") or audience_sync.country_for(cfg.get("currency", "AED"))
        api = audience_sync.MetaAudiences(state.ads_http, s["token"], s.get("version") or meta_ads.settings()["version"])
        res = audience_sync.sync(api, state.audience_sync, client_id, str(s["ad_account"]).replace("act_", ""), rows,
                                 cfg.get("name") or client_id, country)
        log.info("buyer audience sync %s: %s", client_id, {k: v for k, v in res.items() if k != "error"} | ({"error": res["error"][:120]} if res.get("error") else {}))
        return res

    def audience_sync_all() -> None:
        with state.lock:
            due = state.audience_sync.due()
        for cid in due:
            try:
                if state.known(cid) and (is_admin(cid) or state.billing.tier(cid) == "premium"):
                    run_audience_sync(cid)
            except Exception:
                log.exception("buyer audience sync failed for %s", cid)
    state.audience_sync_all = audience_sync_all

    @flask.get("/audiences/<client_id>/meta-sync")
    def audience_sync_status(client_id):
        state.require_key(client_id)
        with state.lock:
            n = len(audiences.buyers(state.store, client_id))
            out = audience_sync.view(state.audience_sync.get(client_id), n)
        out["premium"] = is_admin(client_id) or bool(state.accounts.session_viewer(request.headers.get("X-API-Key", ""))) \
            or state.billing.tier(client_id) == "premium"
        return out

    @flask.post("/audiences/<client_id>/meta-sync")
    def audience_sync_run(client_id):
        """{"enable": true[, "country": "AE"]} turns on the daily sync and syncs now; {"enable": false} stops it
        (the audiences stay in Meta)."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        if body.get("enable") is False:
            with state.lock:
                state.audience_sync.save(client_id, enabled=False)
            return audience_sync_status(client_id)
        require_premium(client_id, "Auto buyer audiences")
        country = str(body.get("country") or "").strip().upper()
        if country:
            if not (len(country) == 2 and country.isalpha()):
                abort(400, "country must be a 2-letter code like AE")
            with state.lock:
                row = state.audience_sync.get(client_id)
                if row and row.get("country") != country:
                    state.audience_sync.save(client_id, country=country, lookalike_id=None)   # new country: new lookalike
                elif not row:
                    state.audience_sync.save(client_id, country=country)
        res = run_audience_sync(client_id)
        out = audience_sync_status(client_id)
        out["result"] = res
        return out

    @flask.get("/export/<client_id>")
    def export_report(client_id):
        """Download the report for a period: ?format=csv (orders) | xlsx (every table) | pdf (ProAds-branded)."""
        state.require_key(client_id)
        fmt = request.args.get("format", "pdf")
        if fmt not in ("csv", "xlsx", "pdf"):
            abort(400, "format must be csv, xlsx or pdf")
        period = request.args.get("period", "30")
        cfg = state.config(client_id)
        cur = cfg.get("currency", "AED")
        with state.lock:
            eng = state.engine(client_id)
            dash = build_dashboard(eng, period, currency=cur, cost_share=state.signals.cost_share(client_id))
            orders = []
            if dash.get("dates"):
                first, last = dash["dates"][0], dash["dates"][-1]
                for p in sorted(eng.store.purchases(client_id), key=lambda x: x.occurred_at):
                    day = p.occurred_at.date().isoformat()
                    if not first <= day <= last:
                        continue
                    refunded = eng.store.refunded_amount(client_id, p.external_id)
                    t = resolve(p, eng.promo_map)
                    came = "Direct / unknown" if t.kind == "unattributed" else \
                        f"{PLATFORM_NAMES.get(t.platform, t.platform.capitalize())} {'ad' if t.kind == 'paid' else 'post'}" + (f" ({t.content})" if t.content not in ("-", "") else "")
                    orders.append({"Date": p.occurred_at.strftime("%Y-%m-%d %H:%M"), "Order ID": p.external_id, "Came from": came,
                                   "Products": "; ".join(f"{it.name or it.sku} x{it.quantity}" for it in p.items),
                                   "Paid": round(p.amount, 2), "Refunded": round(refunded, 2), "Kept": round(max(p.amount - refunded, 0), 2),
                                   "Currency": p.currency or cur, "Payment source": p.source})
        data = {"business": cfg.get("name", client_id), "currency": cur, "dashboard": dash, "orders": orders}
        if fmt != "csv" and (state.windsor.get(client_id) or state.tiktok_ads.get(client_id)):
            try:
                data["tiktok"] = tiktok_results_data(client_id, export.PERIOD_DAYS.get(period, 30))
            except Exception:
                log.warning("export: TikTok results unavailable for %s", client_id, exc_info=True)
        body = {"csv": export.to_csv, "xlsx": export.to_xlsx, "pdf": export.to_pdf}[fmt](data)
        mime = {"csv": "text/csv; charset=utf-8", "pdf": "application/pdf",
                "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}[fmt]
        resp = Response(body, mimetype=mime)
        resp.headers["Content-Disposition"] = f'attachment; filename="{export.filename(data["business"], period, fmt)}"'
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @flask.get("/report/<client_id>")
    def report(client_id):
        state.require_key(client_id)
        with state.lock:
            state.ensure_trained(client_id)
            eng = state.engine(client_id)
            out = {"totals": eng.store.totals(client_id)}
            posts = (state.posts_for(client_id) or None)
            if posts:
                org = OrganicEngine(eng, posts)
                out["report_text"] = org.report()
                out["posts"] = [{"post_id": r.post.post_id, "views": r.post.views, "orders": r.orders,
                                 "real_value": round(r.real_value, 2), "halo_value": round(r.halo_value, 2),
                                 "value_per_1k_views": round(r.value_per_1k, 2), "tags": r.tags}
                                for r in org.scoreboard()]
                out["post_next"] = org.recommend()
            else:
                out["content"] = eng.content_report()
        return out

    @flask.post("/sync/meta/<client_id>")
    def sync_meta(client_id):
        state.require_key(client_id)
        return state.sync_meta(client_id)

    def ai_context(client_id):
        """Aggregated business data for the AI (built under the lock, sent outside it)."""
        with state.lock:
            state.ensure_trained(client_id)
            eng = state.engine(client_id)
            posts = (state.posts_for(client_id) or None)
            org = OrganicEngine(eng, posts) if posts else None
            ctx = business_context(eng, org, state.config(client_id).get("currency", "AED"))
            bench = state.learnings.benchmarks()
            econ_in = state.economics.get(client_id)
            if econ_in:
                e = engines.economics(econ_in)
                ctx["unit_economics"] = {k: e.get(k) for k in ("break_even_cpa", "target_cpa", "lifetime_break_even_cpa", "viable")} | \
                    {"note": "Max the business can pay per customer. Plan budgets, ad counts and stop rules around target_cpa; "
                             "with a small budget, use one ad set and at most 2 ads."}
            if bench:      # rebuilt from the table on every request, so opt-outs and deletions apply at once
                ctx["benchmarks_from_other_businesses"] = {
                    **bench, "note": "Rounded medians across several anonymous businesses. Never describe or guess any "
                                     "single business behind them, and never say how one business differs from them."}
        # the business's ads (live from Meta, cached 10 minutes) and, for ProAds itself, its own growth numbers
        try:
            rep = ads_report_for(client_id, "30")
            if rep.get("has_campaigns"):
                ctx["ads_last_30_days"] = {k: rep.get(k) for k in ("kind", "currency", "totals", "truth", "countries", "placements",
                                                                   "live", "error") if rep.get(k) is not None}
            else:
                ctx["ads_last_30_days"] = "no campaigns published through ProAds yet"
        except Exception as e:
            log.info("ads summary for the AI skipped: %s", e)
        with state.lock:
            ctx["campaigns_published_through_proads"] = [{k: l.get(k) for k in ("name", "status", "conversion")} for l in state.launches.list(client_id)[:10]]
            tt_row = state.tiktok_ads.get(client_id)
            known_cost = state.signals.cost_share(client_id) is not None or any(
                p.cost_of_goods() is not None for p in state.engine(client_id).store.purchases(client_id)[-200:])
        ctx["connections"] = {"meta_pixel": bool(state.connected_meta(client_id)), "tiktok_ad_account": bool(tt_row and tt_row["advertiser_id"]),
                              "meta_ad_account": bool((state.ads_settings(client_id, is_admin(client_id)) or {}).get("ad_account"))}
        if tt_row and tt_row["advertiser_id"]:                 # every campaign in the TikTok account, wherever it was made
            for period, label in (("today", "today"), ("7", "last_7_days"), ("30", "last_30_days")):
                try:
                    t = tiktok_live_data(client_id, period)
                except Exception as e:
                    t = {"error": type(e).__name__}
                ctx.setdefault("tiktok_ad_account_live", {})[label] = {k: t.get(k) for k in ("error", "currency", "totals", "truth", "campaigns", "countries")
                                                                       if t.get(k) is not None}
            ctx["tiktok_ad_account_live"]["note"] = (
                "Live from the business's TikTok ad account: ALL its campaigns, including ones created in TikTok directly. "
                "'results' are purchases as TikTok counts them (its own attribution). 'truth' is ProAds' verified paid orders in "
                "the same days; 'tracked' = those that came with a TikTok click ID. A new campaign is in TikTok's learning phase "
                "for its first days and about 50 purchases; TikTok can also report purchases a day or two late.")
        if not known_cost:
            ctx["profit_note"] = ("The business hasn't given its product cost, so 'real value' / 'real_value' figures are NOT profit "
                                  "(they assume a margin). Never call them profit. Talk about sales and money kept after refunds instead.")
        if is_admin(client_id):
            d = proads_dashboard("30")
            ctx["your_business"] = {
                "what_it_is": PROADS_PRODUCT,
                "how_it_makes_money": "software subscriptions (Pro, Premium) plus 5% of clients' ad spend; it does not sell products, "
                                      "so there are no orders or shop sales. Judge it by sign-ups, companies that become active, "
                                      "paying clients and its own ads.",
                "last_30_days": {m["label"]: m["value"] for m in d["metrics"]},
                "previous_30_days": {m["label"]: m["previous"] for m in d["metrics"] if m["key"] != "paying"},
                "companies_total": d["accounts_total"],
            }
            try:
                a = acquisition_for()
                ctx["your_business"]["paying_subscribers_from_stripe"] = {
                    k: a[k] for k in ("new_subscribers", "first_payments", "renewals", "fees", "refunds",
                                      "service_cost_each", "service_cost_is_estimate")}
                ctx["your_business"]["customer_acquisition_profit_by_campaign"] = a["campaigns"][:10]
            except Exception as e:
                log.info("acquisition summary for the AI skipped: %s", e)
            ctx["note"] = ("This is the ProAds account itself. Empty sales and posts are expected: answer from your_business, "
                           "campaigns and ads_last_30_days.")
        return ctx

    def need_ai() -> MetaAI:
        ai = state.ai or MetaAI()
        if not ai.available:
            abort(503, "AI is not set up: add MODEL_API_KEY from dev.meta.ai")
        return ai

    @flask.post("/ask/<client_id>")
    def ask_endpoint(client_id):
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        question = (body.get("question") or "").strip()
        if not question:
            abort(400, "send JSON with a 'question'")
        ai = need_ai()
        try:
            reply = ask(ai, question, ai_context(client_id), body.get("history"))
        except PermissionError as e:
            abort(503, str(e))
        except RuntimeError as e:
            abort(502, str(e))
        return {"answer": reply.text, "model": reply.model, "cost_usd": reply.cost_usd}

    @flask.post("/campaign/<client_id>")
    def campaign_endpoint(client_id):
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        try:
            budget = float(body.get("daily_budget", 0))
        except (TypeError, ValueError):
            budget = 0
        if budget <= 0:
            abort(400, "send JSON with a positive 'daily_budget'")
        cfg = state.config(client_id)
        own = is_admin(client_id)                       # ProAds advertising itself: the result is a sign-up
        conversion = body.get("conversion") or ("signup" if own else "purchase")
        platform = "tiktok" if body.get("platform") == "tiktok" else "meta"
        tt_goal = str(body.get("tiktok_goal") or "sales")
        if tt_goal not in tiktok_api.GOALS:
            abort(400, "Unknown goal. Choose one of: " + ", ".join(tiktok_api.GOALS))
        if own:
            product, landing = PROADS_PRODUCT, public_base() + "/"
        else:
            product = " ".join(x for x in (cfg.get("name", ""), cfg.get("website", "")) if x)
            with state.lock:                           # what the business really sells: product names from its own site
                titles = [it["title"] for it in state.media.list(client_id) if it.get("title") and it.get("source") != "upload"]
            titles = list(dict.fromkeys(t.strip() for t in titles if t.strip()))[:25]
            if titles:
                product += ". Products on its website include: " + "; ".join(titles)
            landing = cfg.get("website", "")
        if platform == "tiktok":
            cur = ads_currency(client_id) if not tiktok_ads_ready(client_id) else (tiktok_ads_ready(client_id).get("currency") or ads_currency(client_id))
            try:
                minimum = tiktok_api.MIN_ADGROUP_DAILY_USD * billing.fx_rate("USD", cur)
            except Exception:
                minimum = 0
            if minimum and budget < minimum - 0.5:
                abort(400, f"TikTok's minimum is about {math.ceil(minimum)} {cur} a day per ad group (20 USD). Raise the daily budget to at least that.")
        if landing and not re.match(r"^https?://", landing):
            landing = "https://" + landing
        ai = need_ai()
        budget_currency = ads_currency(client_id)
        try:
            ctx = ai_context(client_id)
            if platform == "tiktok":
                with state.lock:                       # what TikTok spend has done so far, per ad
                    sp = state.windsor.spend_by_ad(client_id, (datetime.now(timezone.utc) - timedelta(days=90)).date().isoformat())
                if sp:
                    ctx["tiktok_ads_last_90_days"] = [{k: a[k] for k in ("campaign", "ad_name", "spend", "clicks", "impressions")} for a in sp][:20]
                hit = state.ads_cache.get(("results", client_id))      # what learning needs, from ProAds' own numbers (Home)
                res = hit[1] if hit else None
                wk = datetime.now(timezone.utc) - timedelta(days=7)
                with state.lock:
                    eng = state.engine(client_id)
                    paid7 = sum(1 for p in eng.store.purchases(client_id) if p.occurred_at >= wk
                                and p.amount - eng.store.refunded_amount(client_id, p.external_id) > 0.005)
                ctx["verified_paid_orders_last_7_days"] = paid7
                if res and res.get("cost_per_order"):
                    ctx["cost_per_paid_order_from_proads_campaigns"] = res["cost_per_order"]
                    ctx["budget_needed_for_learning"] = res.get("learning_budget")
            revise = None
            if str(body.get("revision") or "").strip() and body.get("revise_draft_id"):
                with state.lock:
                    prev = state.drafts.get(client_id, str(body["revise_draft_id"]))
                if not prev or not isinstance(prev.get("plan"), dict):
                    abort(404, "That plan isn't available to change any more. Build it again.")
                revise = {"plan": prev["plan"], "change": str(body["revision"]).strip()}
            out = build_campaign(ai, ctx, budget, body.get("goal", ""), body.get("notes", ""),
                                 conversion=conversion, product=product, landing_url=landing,
                                 budget_currency=budget_currency, platform=platform, revise=revise, tiktok_goal=tt_goal, fixed=body.get("fixed") if isinstance(body.get("fixed"), dict) else None)
        except PermissionError as e:
            abort(503, str(e))
        except (RuntimeError, CampaignError) as e:
            abort(502, str(e))
        out["platform"] = platform
        placement = None
        if platform == "tiktok" and not own and tt_goal == "sales" and isinstance(out.get("plan"), dict):
            with state.lock:
                mine = state.tiktok_launches.list(client_id)
            plan_ = out["plan"]
            placement = builder_rules.decide((plan_.get("targeting") or {}).get("countries") or ["AE"], budget, mine,
                                             plan_.get("product_focus") or "", plan_.get("offer") or "none",
                                             force_new=bool(body.get("new_campaign")))
            if placement["action"] == "create_adgroup_in_existing_campaign":       # it goes inside that campaign: same name, new ad group names
                c = placement["campaign"]
                plan_["name"] = c["name"]
                used = {builder_rules.norm(g.get("name")) for g in c.get("ad_groups") or []}
                for st_ in plan_.get("ad_sets") or []:
                    base_name, n = str(st_.get("name") or "Ad group"), 2
                    while builder_rules.norm(st_.get("name")) in used:
                        st_["name"] = f"{base_name} {n}"[:100]; n += 1
        if placement:
            c = placement["campaign"]
            out["placement"] = {"action": placement["action"], "reason": placement["reason"], "cap": placement["cap"],
                                "campaign_id": c["campaign_id"] if c else None, "campaign_name": c["name"] if c else None}
        out["can_publish"] = bool(tiktok_ads_ready(client_id)) if platform == "tiktok" else state.ads_settings(client_id, own) is not None
        with state.lock:
            out["draft_id"] = state.drafts.add(client_id, {k: v for k, v in out.items() if k != "can_publish"})
        return out

    def tiktok_ads_ready(client_id: str) -> Optional[dict]:
        with state.lock:
            row = state.tiktok_ads.get(client_id)
        return row if row and row["advertiser_id"] and row["status"] != "expired" else None

    @flask.get("/tiktok/<client_id>/pixels")
    def tiktok_pixels(client_id):
        state.require_key(client_id)
        row = tiktok_ads_ready(client_id)
        if not row:
            abort(400, "Connect the TikTok ad account first (Connect > TikTok).")
        try:
            px = tiktok_api.pixels(tt_http(), tt_token(client_id, row), row["advertiser_id"])
        except tiktok_api.TikTokAPIError as e:
            abort(502, str(e))
        with state.lock:
            active = state.tiktok.get(client_id)
        return {"pixels": px, "receives_sales": active["pixel_code"] if active else None}

    @flask.post("/campaign/<client_id>/publish-tiktok")
    def campaign_publish_tiktok(client_id):
        """Create the campaign in the business's TikTok ad account, switched OFF until Go live."""
        state.require_key(client_id)
        row = tiktok_ads_ready(client_id)
        if not row:
            abort(400, "Connect the TikTok ad account first (Connect > TikTok).")
        if not is_admin(client_id):
            gate_ads(client_id)
        body = request.get_json(silent=True) or {}
        plan, media_map = body.get("plan"), body.get("media") or {}
        if not isinstance(plan, dict) or not isinstance(media_map, dict):
            abort(400, "send JSON with the 'plan' and its 'media'")
        pixel_id = str(body.get("pixel_id") or "")
        sales_goal = str(plan.get("goal") or "sales") == "sales"
        if sales_goal and not pixel_id:
            abort(400, "Choose the Pixel TikTok should optimise with.")
        landing = (body.get("landing_url") or state.config(client_id).get("website", "")).strip()
        if re.search(r"(instagram|tiktok|facebook)\.com|wa\.me", landing, re.I):
            abort(400, "The ads must open the shop's website (like https://yourshop.com), not a social profile: otherwise sales can't be tracked.")
        try:
            landing = tiktok.tracking_url(landing)        # every sale shows the exact TikTok campaign and ad
        except ValueError as e:
            abort(400, str(e))
        resolved = resolve_media(client_id, media_map)
        videos = {}
        for k, v in resolved.items():
            if isinstance(v, dict) and v.get("tiktok_spark"):
                videos[k] = {"spark": v["tiktok_spark"]}
            elif isinstance(v, dict) and v.get("tiktok_video_id"):
                videos[k] = {"video_id": v["tiktok_video_id"]}
            elif isinstance(v, dict) and v.get("video_bytes"):
                videos[k] = {"data": v["video_bytes"]}
            elif isinstance(v, dict) and v.get("video_url"):
                videos[k] = {"url": v["video_url"]}
        existing_id = str(body.get("existing_campaign_id") or "") if sales_goal else ""      # other goals always get their own campaign
        if existing_id:
            with state.lock:
                base = state.tiktok_launches.get(client_id, existing_id)
            if not base or base.get("status") not in builder_rules.LIVE:
                abort(400, "That campaign isn't available any more. Create a separate campaign instead.")
        try:
            launch = tiktok_api.publish(tt_http(), tt_token(client_id, row), row["advertiser_id"], plan, videos, landing, pixel_id,
                                        str(body.get("event") or plan.get("optimization") or "purchase"),
                                        state.config(client_id).get("name", ""), existing_campaign_id=existing_id)
        except tiktok_api.TikTokAPIError as e:
            abort(502, str(e))
        launch["currency"] = row["currency"] or ads_currency(client_id)
        with state.lock:
            if existing_id:                               # a new ad group in a campaign that exists: keep that campaign's record
                state.tiktok_launches.extend(client_id, existing_id, launch)
                launch = {**base, **{k: launch[k] for k in ("ad_groups", "ads", "adgroup_ids", "added_to_existing")},
                          "status": "PAUSED",           # the new ad groups wait for Go live
                          
                          "added_budget": launch["daily_budget"], "daily_budget": launch["daily_budget"]}
            else:
                state.tiktok_launches.add(client_id, launch)
            if body.get("draft_id"):
                state.drafts.link(client_id, str(body["draft_id"]), launch["campaign_id"])
        log.info("%s created TikTok campaign %s (off)", client_id, launch["campaign_id"])
        return launch

    def who_did() -> str:
        """Who pressed go-live / pause: an AI key (by its name), a sign-in to ProAds, or the business's access key."""
        key = getattr(g, "ai_key", None)
        if getattr(g, "ai_client", None) and key:
            return f'the AI key "{key.get("label") or "AI"}"'
        given = request.headers.get("X-API-Key", "")
        with state.lock:
            session = bool(given) and bool(state.accounts.session_client(given))
        return "someone signed in to ProAds" if session else "the business access key"

    def log_switch(cid: str, name: str, platform: str, status: str, campaign_id: str) -> None:
        on = status == "ACTIVE"
        state.activity.log(cid, "campaign_action", f'Campaign "{name}" ({platform}) was {"switched on" if on else "paused"} by {who_did()}.',
                           f"{campaign_id}:{status}:{int(time.time())}")

    @flask.post("/campaign/<client_id>/tiktok-launch/<campaign_id>")
    def campaign_tiktok_launch(client_id, campaign_id):
        """Go live or pause on TikTok. Going live needs {"confirm": true}: from then on TikTok spends the budget."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        action = body.get("action")
        if action not in ("live", "pause"):
            abort(400, "send {\"action\": \"live\"} or {\"action\": \"pause\"}")
        if action == "live" and body.get("confirm") is not True:
            abort(400, "going live spends money: send \"confirm\": true")
        row = tiktok_ads_ready(client_id)
        with state.lock:
            launch = state.tiktok_launches.get(client_id, campaign_id)
        if not row or not launch:
            abort(404, "unknown TikTok campaign")
        if action == "live" and not is_admin(client_id):
            gate_ads(client_id)
        mine = {str(g.get("id")) for g in launch.get("ad_groups") or []}          # only this campaign's own ad groups
        adgroup_ids = [str(x) for x in (body.get("adgroup_ids") or []) if str(x) in mine][:20]
        try:
            if adgroup_ids:                               # new ad groups added inside an existing campaign
                tiktok_api.set_adgroup_status(tt_http(), tt_token(client_id, row), row["advertiser_id"], adgroup_ids, action == "live")
            if action == "live" or not adgroup_ids:
                tiktok_api.set_campaign_status(tt_http(), tt_token(client_id, row), row["advertiser_id"], campaign_id, action == "live")
        except tiktok_api.TikTokAPIError as e:
            abort(502, str(e))
        status = "ACTIVE" if action == "live" else "PAUSED"
        if adgroup_ids and action == "pause":
            return {**launch, "status": "PAUSED", "adgroup_ids": adgroup_ids}
        with state.lock:
            state.tiktok_launches.set_status(client_id, campaign_id, status)
            if status == "ACTIVE" and not is_admin(client_id):
                state.billing.start_ads_trial(client_id)
        log.info("%s set TikTok campaign %s to %s", client_id, campaign_id, status)
        log_switch(client_id, launch.get("name") or campaign_id, "TikTok", status, campaign_id)
        notify_campaign(client_id, launch.get("name") or campaign_id, "TikTok", status)
        return {**launch, "status": status, "adgroup_ids": []}

    @flask.get("/campaign/<client_id>/history")
    def campaign_history(client_id):
        """Every campaign the builder made, newest first, with its status in Meta if it was published."""
        state.require_key(client_id)
        with state.lock:
            rows = state.drafts.list(client_id)
            launches = {l["campaign_id"]: l for l in state.launches.list(client_id)}
            for r in rows:
                if r["campaign_id"] and r["campaign_id"] not in launches:
                    t = state.tiktok_launches.get(client_id, r["campaign_id"])
                    if t:
                        launches[r["campaign_id"]] = t
        for r in rows:
            l = launches.get(r["campaign_id"]) if r["campaign_id"] else None
            r["status"] = l["status"] if l else ("published" if r["campaign_id"] else "draft")
        return {"history": rows}

    @flask.get("/campaign/<client_id>/history/stats")
    def campaign_history_stats(client_id):
        """Live numbers for every published campaign in the history: spend, impressions, clicks and purchases
        (the platform's own purchase count), from launch until today."""
        state.require_key(client_id)
        hit = state.ads_cache.get(("hist_stats", client_id))
        if hit and time.time() - hit[0] < 600 and not request.args.get("fresh"):
            return hit[1]
        today = datetime.now(timezone.utc).date()
        with state.lock:
            tt = state.store.db.execute("SELECT campaign_id, created_at FROM tiktok_launches WHERE client_id=? AND status<>'REMOVED'",
                                        (client_id,)).fetchall()
            meta_l = state.launches.list(client_id)
            tt_link = state.tiktok_ads.get(client_id)
        stats, errors = {}, []
        if tt and tt_link and tt_link["advertiser_id"]:
            first = min(datetime.fromtimestamp(t or time.time(), timezone.utc).date() for _, t in tt)
            try:
                r = tiktok_api.campaign_totals(tt_http(), tt_token(client_id, tt_link), tt_link["advertiser_id"], [c for c, _ in tt],
                                               first.isoformat(), today.isoformat(), per_campaign=True)
                for c, _ in tt:
                    stats[c] = {**r["by"].get(c, {"spend": 0.0, "impressions": 0, "clicks": 0, "purchases": 0}),
                                "purchases_known": r["purchases_known"], "platform": "TikTok"}
            except Exception as e:
                errors.append(f"TikTok: {str(e)[:120]}")
        s_ = state.ads_settings(client_id, is_admin(client_id)) if meta_l else None
        for l in meta_l if s_ else []:
            try:
                r = state.ads_http.get(f"https://graph.facebook.com/{meta_ads.settings()['version']}/{l['campaign_id']}/insights",
                                       params={"access_token": s_["token"], "fields": "spend,impressions,clicks,actions",
                                               "date_preset": "maximum"}, timeout=20)
                body = r.json()
                if r.status_code != 200 or "error" in body:
                    continue
                row = (body.get("data") or [{}])[0] if body.get("data") else {}
                acts = {a.get("action_type"): int(float(a.get("value") or 0)) for a in row.get("actions") or []}
                buys = next((acts[k] for k in ("omni_purchase", "offsite_conversion.fb_pixel_purchase", "purchase") if k in acts), 0)
                stats[l["campaign_id"]] = {"spend": round(float(row.get("spend") or 0), 2), "impressions": int(float(row.get("impressions") or 0)),
                                           "clicks": int(float(row.get("clicks") or 0)), "purchases": buys, "purchases_known": True, "platform": "Meta"}
            except Exception:
                errors.append("Meta: couldn't read a campaign")
        out = {"stats": stats, "errors": errors[:3], "currency": state.config(client_id).get("currency", "AED")}
        state.ads_cache[("hist_stats", client_id)] = (time.time(), out)
        return out

    @flask.get("/campaign/<client_id>/history/<draft_id>")
    def campaign_history_item(client_id, draft_id):
        state.require_key(client_id)
        with state.lock:
            d = state.drafts.get(client_id, draft_id)
            launch = state.launches.get(client_id, d["campaign_id"]) if d and d.get("campaign_id") else None
            tt_launch = state.tiktok_launches.get(client_id, d["campaign_id"]) if d and d.get("campaign_id") else None
        if not d:
            abort(404, "unknown campaign")
        tiktok_plan = d.get("platform") == "tiktok" or (d.get("plan") or {}).get("platform") == "tiktok"
        d["can_publish"] = bool(tiktok_ads_ready(client_id)) if tiktok_plan else state.ads_settings(client_id, is_admin(client_id)) is not None
        d["launch"] = launch
        d["tiktok_launch"] = tt_launch
        return d

    @flask.post("/campaign/<client_id>/history/<draft_id>/delete")
    def campaign_history_delete(client_id, draft_id):
        state.require_key(client_id)
        with state.lock:
            if not state.drafts.delete(client_id, draft_id):
                abort(404, "unknown campaign")
        return {"deleted": True}

    # ---------------- Competitor X-ray (Premium) ----------------
    def require_premium(client_id, feature: str = "Competitor X-ray"):
        if is_admin(client_id) or state.accounts.session_viewer(request.headers.get("X-API-Key", "")):
            return                                       # ProAds' own account, or the admin looking at a business
        with state.lock:
            tier = state.billing.tier(client_id)
        if tier != "premium":
            resp = jsonify({"error": f"{feature} is part of Premium. Upgrade on Plan & billing.",
                            "needs_plan": True, "needs_tier": "premium"})
            resp.status_code = 402
            abort(resp)

    def meta_token(client_id) -> Optional[str]:
        with state.lock:
            c = state.meta_conns.get(client_id)
        if c and c.get("token"):
            try:
                return meta_connect.decrypt(c["token"])
            except Exception:
                log.warning("could not read the Meta connection of %s", client_id)
        if is_admin(client_id):
            return meta_ads.settings()["token"] or None
        return None

    def library_tokens(client_id) -> list[str]:
        """The Ad Library is public data, but Meta only answers people who confirmed their identity.
        ProAds' own (verified) connection is tried first, so clients don't have to verify themselves."""
        out = []
        env_tok = os.environ.get("PROADS_LIBRARY_TOKEN", "").strip()
        if env_tok:
            out.append(env_tok)
        for admin in sorted(_admins(state)):
            t = meta_token(admin)
            if t and t not in out:
                out.append(t)
        own = meta_token(client_id)
        if own and own not in out:
            out.append(own)
        return out

    @flask.get("/competitors/<client_id>/suggest")
    def competitors_suggest(client_id):
        """Premium: AI-suggested direct competitors for this business and country, each with links to look up their
        ads (Meta Ad Library, TikTok Top Ads) and their shop. Kept for 7 days; ?fresh=1 asks again."""
        state.require_key(client_id)
        require_premium(client_id)
        country = str(request.args.get("country") or "AE").strip().upper()[:2]
        if not (len(country) == 2 and country.isalpha()):
            abort(400, "country must be a 2-letter code like AE")
        if not request.args.get("fresh"):
            with state.lock:
                hit = state.competitor_suggestions.get(client_id, country)
            if hit:
                return {**hit, "country": country}
        cfg = state.config(client_id)
        cur = cfg.get("currency", "AED")
        with state.lock:
            d = build_dashboard(state.engine(client_id), "90", currency=cur, cost_share=state.signals.cost_share(client_id))
        facts = {"name": cfg.get("name", client_id), "website": cfg.get("website", ""), "currency": cur,
                 "top_products": [x["product"] for x in (d.get("products") or [])[:8]],
                 "average_order": next((x["value"] for x in d.get("metrics") or [] if x["key"] == "aov"), None)}
        if is_admin(client_id):
            facts.update({"name": "ProAds", "website": public_base(), "product": PROADS_PRODUCT})
        ai = need_ai()
        try:
            items = competitors.suggest(ai, facts, country)
        except PermissionError as e:
            abort(503, str(e))
        except (competitors.CampaignError, RuntimeError) as e:
            abort(502, f"Couldn't get suggestions right now: {e}")
        with state.lock:
            saved = state.competitor_suggestions.put(client_id, country, items)
        return {**saved, "country": country}

    @flask.post("/competitors/<client_id>/scan")
    def competitors_scan(client_id):
        """A competitor's live ads from Meta's Ad Library, plus what the numbers say."""
        state.require_key(client_id)
        require_premium(client_id)
        body = request.get_json(silent=True) or {}
        if (body.get("pasted") or "").strip():
            ads = competitors.from_pasted(body["pasted"])
        else:
            tokens = library_tokens(client_id)
            if not tokens:
                abort(409, "Connect your Facebook & Instagram first (Connect), or paste the competitor's ads.")
            q = (body.get("query") or "").strip()
            page_ids = re.findall(r"\d{6,}", q) if re.search(r"facebook\.com|^\d{6,}$", q) else []
            country = (body.get("country") or "AE").strip().upper()[:2]
            ads, err = None, None
            deadline = time.time() + 55                   # stay well inside the hosting's request limit
            for token in tokens:
                left = deadline - time.time()
                if left < 8:
                    break
                try:
                    ads = competitors.scan(state.ads_http, token, meta_ads.settings()["version"], query=q,
                                           page_ids=page_ids or None, country=country, timeout=min(25, left))
                    break
                except competitors.ScanError as e:
                    err = e
                    log.info("Ad Library scan failed with one token: %s", e)
            if ads is None:
                abort(502, str(err))
        return {"ads": ads, "summary": competitors.summarize(ads)}

    @flask.post("/competitors/<client_id>/conquest")
    def competitors_conquest(client_id):
        """Win the customers competitors' ads warm up: keywords, targeting, honest comparison scripts and a creator
        brief, built from the business's own sales facts. Nothing is published; it's a plan to use."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        pay = conquest_access(client_id)
        if not pay["can_build"]:
            msg = ("You've used this month's Win their customers plans. More next month."
                   if pay["premium"] else "Win their customers is part of Premium. Upgrade on Plan & billing.")
            resp = jsonify({"error": msg, "needs_tier": None if pay["premium"] else "premium", **pay})
            resp.status_code = 402
            abort(resp)
        names = [n.strip()[:60] for n in re.split(r"[,\n]", str(body.get("competitors", ""))) if n.strip()][:5]
        if not names:
            abort(400, "Type one or more competitor names, separated by commas.")
        ads = [competitors.normalize_client(a) for a in body.get("ads") or [] if isinstance(a, dict)][:20]
        cfg = state.config(client_id)
        cur = cfg.get("currency", "AED")
        with state.lock:
            d = build_dashboard(state.engine(client_id), "90", currency=cur, cost_share=state.signals.cost_share(client_id))
        m = {x["key"]: x["value"] for x in d.get("metrics") or []}
        facts = {"name": cfg.get("name", client_id), "website": cfg.get("website", ""), "currency": cur,
                 "orders_90_days": m.get("orders"), "average_order": m.get("aov"), "refund_rate": d.get("refund_rate"),
                 "returning_rate": d.get("returning_rate"),
                 "top_products": [{"product": x["product"], "units": x["units"], "average_price": round(x["sales"] / x["units"], 2) if x["units"] else None}
                                  for x in d.get("products") or []]}
        if is_admin(client_id):
            facts.update({"name": "ProAds", "website": public_base(), "product": PROADS_PRODUCT})
        ai = need_ai()
        try:
            out = competitors.conquest_plan(ai, names, facts, ads, str(body.get("notes", ""))[:500])
        except PermissionError as e:
            abort(503, str(e))
        except (RuntimeError, CampaignError) as e:
            abort(502, str(e))
        country = (str(body.get("country") or "AE").strip().upper() or "AE")[:2]
        out["libraries"] = [competitors.library_links(n, country) for n in names]
        out["facts"] = facts
        with state.lock:
            out["plan_id"] = state.conquest.save(client_id, names, {k: out[k] for k in ("plan", "libraries")}, pay["next"])
        out["access"] = conquest_access(client_id)
        return out

    def conquest_access(client_id: str) -> dict:
        """Win their customers is part of Premium (a fair-use number of plans a month); free for ProAds/admins.
        Plans bought earlier, when it was sold on its own, can still be used."""
        prices = competitors.conquest_prices()
        free = is_admin(client_id) or bool(state.accounts.session_viewer(request.headers.get("X-API-Key", "")))
        with state.lock:
            premium = state.billing.tier(client_id) == "premium"
            used = state.conquest.included_used(client_id)
            bought = state.conquest.bought_left(client_id)
        included_left = max(prices["included"] - used, 0) if premium else 0
        nxt = "free" if free else "included" if included_left else "bought" if bought > 0 else None
        return {"can_build": nxt is not None, "next": nxt, "premium": premium, "included": prices["included"] if premium else 0,
                "included_left": included_left, "bought_left": bought, "free": free,
                "price": prices["premium_price"] if premium else prices["price"], "currency": prices["currency"],
                "pay_available": billing.available()}

    @flask.get("/competitors/<client_id>/conquest")
    def conquest_status(client_id):
        state.require_key(client_id)
        with state.lock:
            plans = state.conquest.plans(client_id)
        return {"access": conquest_access(client_id), "plans": plans}

    @flask.post("/competitors/<client_id>/conquest/checkout")
    def conquest_buy(client_id):
        """No longer sold on its own: Win their customers is part of Premium."""
        state.require_key(client_id)
        abort(410, "Win their customers is now part of Premium. Upgrade on Plan & billing.")
        stripe = stripe_api()
        acc = conquest_access(client_id)
        with state.lock:
            b = state.billing.get(client_id) or {}
        acct = state.accounts.get(client_id) or {}
        try:
            url = competitors.conquest_checkout(stripe, client_id, acct.get("email", ""), b.get("customer_id"), public_base(), acc["price"])
        except billing.BillingError as e:
            abort(502, f"Stripe: {e}")
        return {"url": url}

    @flask.post("/competitors/<client_id>/counter")
    def competitors_counter(client_id):
        """An original campaign built to beat the competitor's ads; saved to the campaign history."""
        state.require_key(client_id)
        require_premium(client_id)
        body = request.get_json(silent=True) or {}
        ads = body.get("ads") if isinstance(body.get("ads"), list) else []
        ads = [competitors.normalize_client(a) for a in ads if isinstance(a, dict)][:40]
        if not ads:
            abort(400, "scan a competitor first")
        try:
            budget = float(body.get("daily_budget", 0))
        except (TypeError, ValueError):
            budget = 0
        if budget <= 0:
            abort(400, "send JSON with a positive 'daily_budget'")
        cfg = state.config(client_id)
        own = is_admin(client_id)
        conversion = body.get("conversion") or ("signup" if own else "purchase")
        if own:
            product, landing = PROADS_PRODUCT, public_base() + "/"
        else:
            product = " ".join(x for x in (cfg.get("name", ""), cfg.get("website", "")) if x)
            landing = cfg.get("website", "")
        if landing and not re.match(r"^https?://", landing):
            landing = "https://" + landing
        ai = need_ai()
        try:
            out = competitors.counter_campaign(ai, ads, ai_context(client_id), budget, conversion, product, landing,
                                               ads_currency(client_id), body.get("notes", ""))
        except PermissionError as e:
            abort(503, str(e))
        except (RuntimeError, CampaignError) as e:
            abort(502, str(e))
        out["can_publish"] = state.ads_settings(client_id, own) is not None
        if not out["problems"]:
            with state.lock:
                out["draft_id"] = state.drafts.add(client_id, {k: v for k, v in out.items() if k != "can_publish"})
        return out

    def ads_currency(client_id) -> str:
        """Budgets are in the currency the client's ad account bills in."""
        with state.lock:
            v = meta_connect.public_view(state.meta_conns.get(client_id))
        return (v.get("currency") if v.get("connected") and v.get("currency") else
                state.config(client_id).get("currency", "AED")).upper()

    def needs_payment(client_id) -> bool:
        """Ads are free to test for a few days; after that a plan is needed (organic stays free)."""
        if is_admin(client_id) or not billing.available():
            return False
        with state.lock:
            return not state.billing.ads_access(client_id)["allowed"]

    def gate_ads(client_id):
        """Same rule as Meta: after the free ad test, ads need a card on file."""
        if needs_payment(client_id):
            days = billing.ads_trial_days()
            resp = jsonify({"error": f"Your free {days:g}-day ad test has ended. Add your card on Plan & billing "
                                     "to keep running ads. Organic tools stay free.", "needs_plan": True})
            resp.status_code = 402
            abort(resp)

    def publisher(client_id, gate: bool = True):
        if gate and needs_payment(client_id):
            days = billing.ads_trial_days()
            resp = jsonify({"error": f"Your free {days:g}-day ad test has ended. Add your card on Plan & billing "
                                     "to keep running ads. Organic tools stay free.", "needs_plan": True})
            resp.status_code = 402
            abort(resp)
        s = state.ads_settings(client_id, is_admin(client_id))
        if s is None:
            abort(409, "Connect your Facebook & Instagram first (Connect), and pick an ad account, Page and Pixel.")
        return meta_ads.Publisher(state.ads_http, s)

    # ---------------- media library: the client's own photos and videos for ads ----------------
    def media_http():
        if state.media_http is not None:
            return state.media_http
        import requests
        return requests

    def media_resolver():
        import socket
        return state.media_resolver or socket.getaddrinfo

    def media_view(it: dict) -> dict:
        labels = {"none": None, "enhanced": "Enhanced (sharpened and enlarged, nothing changed)",
                  "generated": "AI-generated: check it shows your product accurately"}
        return {**it, "label": labels.get(it.get("ai") or "none"), "needs_approval": not it.get("approved"),
                "usable": it["kind"] == "video" or it.get("quality") in ("good", "ok")}

    def store_image(client_id: str, raw: bytes, item: dict) -> Optional[int]:
        w, h = media.measure(raw)
        q = media.quality(w, h)
        if q == "tiny":
            return None
        jpg = media.to_jpeg(raw)
        with state.lock:
            return state.media.add(client_id, {**item, "kind": "image", "width": w, "height": h, "quality": q}, jpg)

    @flask.post("/media/<client_id>/scan")
    def media_scan(client_id):
        """Collect photos and videos from the client's own website."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        site = (body.get("url") or ((public_base() + "/") if is_admin(client_id) else
                                    (state.accounts.get(client_id) or {}).get("website") or
                                    state.config(client_id).get("website", ""))).strip()
        if not site:
            abort(400, "Add your website address first.")
        http, res = media_http(), media_resolver()
        try:
            found = media.discover(http, site, res)
        except media.MediaError as e:
            abort(400, str(e))
        added = skipped = 0
        for c in found:
            if c["kind"] == "video":
                with state.lock:
                    if state.media.add(client_id, {"source": "website", "origin": c["origin"], "url": c["url"], "kind": "video",
                                                   "title": c["title"], "poster": c["poster"], "quality": "video"}, None):
                        added += 1
                continue
            try:
                raw, ctype, _ = media.safe_get(http, c["url"], media.MAX_IMAGE, res)
                if store_image(client_id, raw, {"source": "website", "origin": c["origin"], "url": c["url"],
                                                "title": c["title"], "price": c["price"]}):
                    added += 1
                else:
                    skipped += 1
            except media.MediaError:
                skipped += 1
        with state.lock:
            items = [media_view(i) for i in state.media.list(client_id)]
        return {"added": added, "skipped": skipped, "items": items}

    @flask.get("/media/<client_id>")
    def media_list(client_id):
        state.require_key(client_id)
        with state.lock:
            items = [media_view(i) for i in state.media.list(client_id)]
        return {"items": items}

    @flask.get("/media/<client_id>/<int:item_id>/image")
    def media_image(client_id, item_id):
        state.require_key(client_id)
        with state.lock:
            blob = state.media.blob(client_id, item_id)
        if not blob:
            abort(404, "No picture stored for this item.")
        from flask import Response
        return Response(blob, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    @flask.post("/media/<client_id>/upload")
    def media_upload(client_id):
        state.require_key(client_id)
        raw = request.get_data()
        if len(raw) > media.MAX_IMAGE:
            abort(400, "That picture is larger than 12 MB.")
        try:
            iid = store_image(client_id, raw, {"source": "upload", "origin": "your upload",
                                               "url": f"upload:{secrets.token_hex(8)}", "title": request.args.get("title", "")[:120]})
        except media.MediaError as e:
            abort(400, str(e))
        if not iid:
            abort(400, "That picture is too small to use in an ad.")
        with state.lock:
            return media_view(state.media.get(client_id, iid))

    @flask.post("/media/<client_id>/upload-video")
    def media_upload_video(client_id):
        """A video file (MP4 or MOV) for video ads. Sent straight to Meta when an ad uses it."""
        state.require_key(client_id)
        raw = request.get_data()
        if len(raw) > VIDEO_MAX:
            abort(400, "That video is larger than 120 MB. Export it smaller (1080p is plenty for Instagram).")
        if raw[4:8] != b"ftyp":
            abort(400, "That isn't an MP4 or MOV video. Export it as MP4 and try again.")
        with state.lock:
            iid = state.media.add(client_id, {"source": "upload", "origin": "your upload", "kind": "video", "quality": "video",
                                              "url": f"upload-video:{secrets.token_hex(8)}",
                                              "title": request.args.get("title", "")[:120]}, raw)
            return media_view(state.media.get(client_id, iid))

    @flask.get("/media/<client_id>/<int:item_id>/video")
    def media_video(client_id, item_id):
        state.require_key(client_id)
        with state.lock:
            it, blob = state.media.get(client_id, item_id), state.media.blob(client_id, item_id)
        if not it or it["kind"] != "video" or not blob:
            abort(404, "No video stored for this item.")
        from flask import Response
        return Response(blob, mimetype="video/mp4", headers={"Cache-Control": "private, max-age=86400"})

    @flask.post("/media/<client_id>/<int:item_id>/enhance")
    def media_enhance(client_id, item_id):
        """Bigger and sharper with ordinary image processing. Nothing is invented, so no approval is needed."""
        state.require_key(client_id)
        with state.lock:
            it, blob = state.media.get(client_id, item_id), state.media.blob(client_id, item_id)
        if not it or not blob:
            abort(404, "Picture not found.")
        out = media.enhance(blob)
        w, h = media.measure(out)
        with state.lock:
            nid = state.media.add(client_id, {"source": "enhanced", "origin": it["origin"], "url": f"enhanced:{item_id}",
                                              "kind": "image", "width": w, "height": h, "quality": media.quality(w, h),
                                              "title": it["title"], "price": it["price"], "ai": "enhanced",
                                              "parent_id": item_id}, out)
            if not nid:
                nid = state.store.db.execute("SELECT id FROM media_items WHERE client_id=? AND url=?",
                                             (client_id, f"enhanced:{item_id}")).fetchone()[0]
            return media_view(state.media.get(client_id, nid))

    @flask.post("/media/<client_id>/<int:item_id>/similar")
    def media_similar(client_id, item_id):
        """An AI image made to look like the original. It stays unusable until the owner confirms it's accurate."""
        state.require_key(client_id)
        ai = state.ai or MetaAI()
        if not ai.api_key:
            abort(503, "Making AI pictures needs Meta's AI (MODEL_API_KEY); the backup AI can write but not draw. "
                       "Use Enhance to make the photo bigger and sharper instead.")
        with state.lock:
            it, blob = state.media.get(client_id, item_id), state.media.blob(client_id, item_id)
        if not it or not blob:
            abort(404, "Picture not found.")
        try:
            desc = ai.describe_image(media.to_jpeg(blob, 1024), it.get("title") or "")
            prompt = ("Professional advertising photo, sharp, well lit, high resolution. Recreate faithfully, same subject, "
                      "same colours and details, no extra text or logos: " + desc)
            img = ai.generate_image(prompt)
        except PermissionError as e:
            msg = ("Meta's AI is blocked by the billing problem on the Meta Model API account, so it can't make pictures right now. "
                   "Use Enhance instead, or fix billing at dev.meta.ai.") if "billing" in str(e).lower() or "restrict" in str(e).lower() \
                else "Meta's AI refused to make the picture. Use Enhance instead."
            abort(402 if "billing" in str(e).lower() else 503, msg)
        except Exception as e:
            log.warning("similar image for %s/%s failed: %s", client_id, item_id, e)
            abort(502, "The AI couldn't make a similar image right now. Try enhancing the photo instead.")
        try:
            w, h = media.measure(img)
        except media.MediaError:
            abort(502, "The AI returned something that isn't a picture.")
        with state.lock:
            nid = state.media.add(client_id, {"source": "generated", "origin": it["origin"],
                                              "url": f"generated:{item_id}:{secrets.token_hex(4)}", "kind": "image",
                                              "width": w, "height": h, "quality": media.quality(w, h), "title": it["title"],
                                              "price": it["price"], "ai": "generated", "parent_id": item_id,
                                              "approved": 0, "prompt": prompt[:4000]}, media.to_jpeg(img))
            return media_view(state.media.get(client_id, nid))

    @flask.post("/media/<client_id>/<int:item_id>/approve")
    def media_approve(client_id, item_id):
        state.require_key(client_id)
        if (request.get_json(silent=True) or {}).get("accurate") is not True:
            abort(400, "Confirm the picture shows your product or service accurately.")
        with state.lock:
            if not state.media.get(client_id, item_id):
                abort(404, "Picture not found.")
            state.media.approve(client_id, item_id)
            return media_view(state.media.get(client_id, item_id))

    @flask.post("/media/<client_id>/<int:item_id>/hide")
    def media_hide(client_id, item_id):
        state.require_key(client_id)
        with state.lock:
            state.media.hide(client_id, item_id)
        return {"ok": True}

    @flask.post("/media/<client_id>/tiktok")
    def media_tiktok(client_id):
        """Videos already in the business's TikTok ad account, added to its media library (for TikTok ads)."""
        state.require_key(client_id)
        row = tiktok_ads_ready(client_id)
        if not row:
            abort(400, "Connect the TikTok ad account first (Connect > TikTok).")
        try:
            vids = tiktok_api.library_videos(tt_http(), tt_token(client_id, row), row["advertiser_id"])
        except tiktok_api.TikTokAPIError as e:
            abort(502, str(e))
        added = 0
        with state.lock:
            for v in vids:
                if state.media.add(client_id, {"source": "tiktok", "origin": "TikTok ad account", "kind": "video",
                                               "url": "tiktok-video:" + v["video_id"], "title": (v["name"] or "TikTok video")[:120],
                                               "poster": v["cover"], "width": v["width"], "height": v["height"],
                                               "quality": "video", "ai": "none"}, None):
                    added += 1
        return {"added": added, "found": len(vids)}

    @flask.post("/media/<client_id>/tiktok-posts")
    def media_tiktok_posts(client_id):
        """The business's own TikTok posts (if its TikTok account is linked to the ad account): usable as Spark Ads."""
        state.require_key(client_id)
        row = tiktok_ads_ready(client_id)
        if not row:
            abort(400, "Connect the TikTok ad account first (Connect > TikTok).")
        try:
            posts, problems = tiktok_api.tiktok_posts(tt_http(), tt_token(client_id, row), row["advertiser_id"])
        except tiktok_api.TikTokAPIError as e:
            posts, problems = [], [str(e)]
        added = 0
        with state.lock:
            for p_ in posts:
                if state.media.add(client_id, {"source": "tiktok", "origin": "TikTok post" + (" · @" + p_["account"] if p_["account"] else ""),
                                               "kind": "video", "quality": "video", "ai": "none",
                                               "url": "tiktok-post:" + ":".join((p_["identity_type"], p_["identity_id"], p_["bc_id"], p_["item_id"])),
                                               "title": p_["text"] or "TikTok post", "poster": p_["cover"]}, None):
                    added += 1
        why = "" if posts else ("TikTok didn't let ProAds read the posts: " + "; ".join(dict.fromkeys(problems))[:400] +
                                ". Link Bynawi's TikTok account to the Business Center (Business Center > Accounts > TikTok accounts) "
                                "and allow it for this ad account, or we apply for the TikTok Accounts permission.")
        return {"added": added, "found": len(posts), "why": why}

    @flask.post("/media/<client_id>/social")
    def media_social(client_id):
        """Photos and videos from the client's own Facebook Page and Instagram posts."""
        state.require_key(client_id)
        s = state.ads_settings(client_id, is_admin(client_id))
        if not s:
            abort(400, "Connect Facebook & Instagram first.")
        pub = meta_ads.Publisher(state.ads_http, s)
        added, problems = 0, []
        http, res = media_http(), media_resolver()
        try:
            page = pub._get(s["page_id"], "access_token", "reading your Page")
            ptok = page.get("access_token") or s["token"]
            r = state.ads_http.get(f"https://graph.facebook.com/{s.get('version', 'v25.0')}/{s['page_id']}/posts",
                                   params={"fields": "id,message,full_picture,attachments{media_type,media,url}",
                                           "limit": 40, "access_token": ptok}, timeout=30).json()
            if r.get("error"):
                raise meta_ads.PublishError(r["error"].get("message", "Meta refused"))
            for post in r.get("data") or []:
                att = ((post.get("attachments") or {}).get("data") or [{}])[0]
                if (att.get("media_type") or "").lower() == "video" and (att.get("media") or {}).get("source"):
                    with state.lock:
                        if state.media.add(client_id, {"source": "facebook", "origin": "Facebook post", "kind": "video",
                                                       "url": att["media"]["source"], "title": (post.get("message") or "")[:120],
                                                       "poster": post.get("full_picture") or "", "quality": "video"}, None):
                            added += 1
                elif post.get("full_picture"):
                    try:
                        raw, _, _ = media.safe_get(http, post["full_picture"], media.MAX_IMAGE, res)
                        if store_image(client_id, raw, {"source": "facebook", "origin": "Facebook post",
                                                        "url": post["full_picture"], "title": (post.get("message") or "")[:120]}):
                            added += 1
                    except media.MediaError:
                        pass
        except meta_ads.PublishError as e:
            problems.append("Facebook Page: " + str(e)[:200])
        if s.get("instagram_id"):
            try:
                r = state.ads_http.get(f"https://graph.facebook.com/{s.get('version', 'v25.0')}/{s['instagram_id']}/media",
                                       params={"fields": "id,media_type,media_url,thumbnail_url,caption", "limit": 40,
                                               "access_token": s["token"]}, timeout=30).json()
                if r.get("error"):
                    raise meta_ads.PublishError(r["error"].get("message", "Meta refused"))
                for m in r.get("data") or []:
                    if m.get("media_type") == "VIDEO" and m.get("media_url"):
                        with state.lock:
                            if state.media.add(client_id, {"source": "instagram", "origin": "Instagram post", "kind": "video",
                                                           "url": m["media_url"], "title": (m.get("caption") or "")[:120],
                                                           "poster": m.get("thumbnail_url") or "", "quality": "video"}, None):
                                added += 1
                    elif m.get("media_url"):
                        try:
                            raw, _, _ = media.safe_get(http, m["media_url"], media.MAX_IMAGE, res)
                            if store_image(client_id, raw, {"source": "instagram", "origin": "Instagram post",
                                                            "url": m["media_url"], "title": (m.get("caption") or "")[:120]}):
                                added += 1
                        except media.MediaError:
                            pass
            except meta_ads.PublishError as e:
                problems.append("Instagram: " + str(e)[:200])
        if problems and not added:
            abort(403, "Meta didn't share your posts yet. " + " ".join(problems) +
                  " This needs Meta's approval of ProAds (in progress); your website photos work meanwhile.")
        return {"added": added, "problems": problems}

    @flask.post("/media/<client_id>/suggest")
    def media_suggest(client_id):
        """The best media for each ad in a plan: {"<set>-<ad>": item}."""
        state.require_key(client_id)
        plan = (request.get_json(silent=True) or {}).get("plan") or {}
        with state.lock:
            items = state.media.list(client_id)
        out, used = {}, set()
        for i, s in enumerate([x for x in plan.get("ad_sets") or [] if x.get("ads")]):
            for j, ad in enumerate(s["ads"]):
                text = " ".join(str(ad.get(k) or "") for k in ("headline", "primary_text", "offer", "hook"))
                ranked = [x for x in media.rank(items, text) if x["approved"]]
                pick = next((x for x in ranked if x["id"] not in used), ranked[0] if ranked else None)
                if pick:
                    used.add(pick["id"])
                    out[f"{i}-{j}"] = media_view(pick)
        return {"suggestions": out}

    def resolve_media(client_id: str, images: dict) -> dict:
        """'media:<id>' -> the stored picture (or a video to hand to Meta). AI images must be approved first."""
        out = {}
        for k, v in images.items():
            if isinstance(v, str) and v.startswith("media:"):
                try:
                    iid = int(v.split(":", 1)[1])
                except ValueError:
                    abort(400, "Unknown media item.")
                with state.lock:
                    it, blob = state.media.get(client_id, iid), state.media.blob(client_id, iid)
                if not it:
                    abort(400, "A chosen picture no longer exists. Pick another.")
                if not it["approved"]:
                    abort(400, "An AI-generated picture hasn't been confirmed as accurate yet. Confirm it or pick another.")
                if it["kind"] == "video" and blob:                 # an uploaded file: Meta gets the bytes directly
                    out[k] = {"video_bytes": blob, "name": it.get("title") or "video"}
                    continue
                if it["kind"] == "video" and str(it.get("url") or "").startswith("tiktok-video:"):
                    out[k] = {"tiktok_video_id": it["url"].split(":", 1)[1]}
                    continue
                if it["kind"] == "video" and str(it.get("url") or "").startswith("tiktok-post:"):
                    t, iid, bc, item = it["url"].split(":", 1)[1].split(":", 3)
                    out[k] = {"tiktok_spark": {"identity_type": t, "identity_id": iid, "bc_id": bc, "item_id": item}}
                    continue
                if it["kind"] == "video":
                    thumb = None
                    if it.get("poster"):
                        try:
                            raw, _, _ = media.safe_get(media_http(), it["poster"], media.MAX_IMAGE, media_resolver())
                            thumb = base64.b64encode(media.to_jpeg(raw)).decode()
                        except media.MediaError:
                            thumb = None
                    out[k] = {"video_url": it["url"], "thumb": thumb}
                else:
                    if not blob:
                        abort(400, "A chosen picture is missing. Pick another.")
                    out[k] = base64.b64encode(blob).decode()
            else:
                out[k] = v
        return out

    @flask.post("/campaign/<client_id>/publish")
    def campaign_publish(client_id):
        """Create the campaign in the client's Meta ad account, everything paused."""
        state.require_key(client_id)
        pub = publisher(client_id)
        body = request.get_json(silent=True) or {}
        plan, images = body.get("plan"), body.get("images")
        if not isinstance(plan, dict) or not isinstance(images, dict):
            abort(400, "send JSON with the 'plan' and its 'images'")
        landing = (body.get("landing_url") or (public_base() + "/" if is_admin(client_id)
                                                else state.config(client_id).get("website", ""))).strip()
        if landing and not re.match(r"^https?://", landing):
            landing = "https://" + landing
        landing = landing.replace("http://", "https://", 1) if landing.startswith("http://") else landing
        images = resolve_media(client_id, images)
        if any(isinstance(v, dict) and (v.get("tiktok_video_id") or v.get("tiktok_spark")) for v in images.values()):
            abort(400, "A video from the TikTok ad account can only be used for TikTok ads. Upload the video file, or pick another.")
        mode = body.get("placements") or "automatic"
        if mode not in meta_ads.PLACEMENTS:
            abort(400, "Unknown placement choice.")
        plan = {**plan, "placement_mode": mode}
        try:
            launch = pub.publish(plan, images, landing, ads_currency(client_id))
        except meta_ads.PublishError as e:
            abort(502, str(e))
        with state.lock:
            state.launches.add(client_id, launch)
            if body.get("draft_id"):
                state.drafts.link(client_id, str(body["draft_id"]), launch["campaign_id"])
        log.info("%s published campaign %s (paused)", client_id, launch["campaign_id"])
        return launch

    @flask.post("/campaign/<client_id>/launch/<campaign_id>")
    def campaign_launch(client_id, campaign_id):
        """Go live or pause. Going live needs {"confirm": true}: from then on Meta spends the budget."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        action = body.get("action")
        if action not in ("live", "pause"):
            abort(400, "send {\"action\": \"live\"} or {\"action\": \"pause\"}")
        if action == "live" and body.get("confirm") is not True:
            abort(400, "going live spends money: send \"confirm\": true")
        with state.lock:
            launch = state.launches.get(client_id, campaign_id)
        if not launch:
            abort(404, "unknown campaign")
        status = "ACTIVE" if action == "live" else "PAUSED"
        try:
            publisher(client_id, gate=action == "live").set_status(launch, status)
        except meta_ads.PublishError as e:
            abort(502, str(e))
        with state.lock:
            state.launches.set_status(client_id, campaign_id, status)
            if status == "ACTIVE" and not is_admin(client_id):
                state.billing.start_ads_trial(client_id)
        log.info("%s set campaign %s to %s", client_id, campaign_id, status)
        log_switch(client_id, launch.get("name") or campaign_id, "Facebook & Instagram", status, campaign_id)
        notify_campaign(client_id, launch.get("name") or campaign_id, "Facebook & Instagram", status)
        return {**launch, "status": status}

    launch_checked: dict = {}

    def sync_launch_status(client_id: str, force: bool = False) -> dict:
        """Make ProAds show what Meta really shows: a campaign switched off, deleted or with no running ad in
        Ads Manager stops being called "Live" here. Checked at most every 2 minutes per client."""
        if not force and time.time() - launch_checked.get(client_id, 0) < 120:
            return {}
        launch_checked[client_id] = time.time()
        with state.lock:
            launches = state.launches.list(client_id)
        s = state.ads_settings(client_id, is_admin(client_id))
        if not launches or not s:
            return {}
        try:
            real = meta_ads.Publisher(state.ads_http, s).live_states([l["campaign_id"] for l in launches])
        except Exception as e:                         # Meta unreachable: keep showing the last known state
            log.warning("campaign status check for %s failed: %s", client_id, e)
            return {}
        changed = {}
        with state.lock:
            for l in launches:
                now = real.get(l["campaign_id"])
                if not now or now == l["status"]:
                    continue
                if l["status"] == "PAUSED_BILLING" and now in ("PAUSED", "NOT_RUNNING"):
                    continue                           # ProAds paused it for an unpaid plan: keep that reason
                state.launches.set_status(client_id, l["campaign_id"], now)
                changed[l["campaign_id"]] = now
        if changed:
            log.info("campaign status for %s updated from Meta: %s", client_id, changed)
        return changed
    state.sync_launch_status = sync_launch_status

    tt_checked: dict = {}

    def sync_tiktok_status(client_id: str, force: bool = False) -> dict:
        """The same for TikTok: a campaign paused or deleted in TikTok Ads Manager stops being called active here.
        Checked at most every 2 minutes per client."""
        if not force and time.time() - tt_checked.get(client_id, 0) < 120:
            return {}
        tt_checked[client_id] = time.time()
        with state.lock:
            rows = state.store.db.execute("SELECT campaign_id, status FROM tiktok_launches WHERE client_id=? AND status<>'REMOVED'",
                                          (client_id,)).fetchall()
            link = state.tiktok_ads.get(client_id)
        if not rows or not link or not link["advertiser_id"]:
            return {}
        try:
            real = tiktok_api.campaign_states(tt_http(), tt_token(client_id, link), link["advertiser_id"], [r[0] for r in rows])
        except Exception as e:                           # TikTok unreachable: keep the last known state
            log.warning("TikTok campaign status check for %s failed: %s", client_id, e)
            return {}
        changed = {}
        with state.lock:
            for cid_, old in rows:
                now = real.get(cid_)
                if not now or now == old or (old == "PAUSED_BILLING" and now == "PAUSED"):
                    continue
                state.tiktok_launches.set_status(client_id, cid_, now)
                changed[cid_] = now
                nm = (state.tiktok_launches.get(client_id, cid_) or {}).get("name") or cid_
                state.activity.log(client_id, "tt_campaign", f"ProAds saw your TikTok campaign \"{nm}\" " +
                                   ("deleted in TikTok." if now == "REMOVED" else "switched off in TikTok."), f"{cid_}:{now}:{int(time.time() // 3600)}")
        if changed:
            log.info("TikTok campaign status for %s updated: %s", client_id, changed)
            state.drop_ad_caches(client_id)
        return changed
    state.sync_tiktok_status = sync_tiktok_status

    def sync_all_launch_status() -> None:
        for cid in state.launches.clients():
            try:
                sync_tiktok_status(cid, force=True)
                sync_launch_status(cid, force=True)
            except Exception:
                log.exception("campaign status check failed for %s", cid)
    state.sync_all_launch_status = sync_all_launch_status

    # ---------------- connect ChatGPT, Claude or any AI assistant (read only) ----------------
    @flask.get("/ai-access/<client_id>")
    def ai_access_list(client_id):
        state.require_key(client_id)
        with state.lock:
            return {"keys": state.ai_keys.list(client_id), "base": public_base(), "max": ai_access.MAX_ACTIVE,
                    "openapi": public_base() + "/ai/openapi.json", "mcp": public_base() + "/ai/mcp"}

    @flask.post("/ai-access/<client_id>")
    def ai_access_create(client_id):
        """A new AI key, read only unless the business chooses full access. Shown once; only its hash is kept."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        label = str(body.get("label") or "My AI")
        scope = "full" if body.get("scope") in ("full", "write") else "read"
        with state.lock:
            made = state.ai_keys.create(client_id, label, scope)
        if not made:
            abort(400, f"You already have {ai_access.MAX_ACTIVE} AI keys. Remove one first.")
        log.info("AI key %s (%s) created for %s", made[0], scope, client_id)
        return {"id": made[0], "key": made[1], "scope": scope,
                "note": "Copy it now. It is shown only once. " + ("It can read your numbers, plan and publish campaigns (always created paused) and pause or resume them. Nothing else."
                                                                if scope == "full" else "It can only read your numbers.")}

    @flask.post("/ai-access/<client_id>/<int:key_id>/revoke")
    def ai_access_revoke(client_id, key_id):
        state.require_key(client_id)
        with state.lock:
            ok = state.ai_keys.revoke(client_id, key_id)
        return {"ok": ok}

    def ai_client() -> str:
        """The business behind a read-only AI key (Authorization: Bearer pak_...). Wrong keys are rate limited."""
        lock_key = f"ai:{client_ip()}"
        wait = state.login_limiter.locked_for(lock_key)
        if wait:
            abort(429, f"Too many wrong keys. Try again in {wait // 60 + 1} minutes.")
        auth = request.headers.get("Authorization", "")
        key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        # some apps reserve "Authorization": a custom header name or the key inside the address works too
        key = key or (request.headers.get("X-ProAds-Key") or "").strip() or (request.view_args or {}).get("key", "")
        with state.lock:
            found = state.ai_keys.lookup(key) if key else None
        if not found:
            if key:                                          # only a key that was sent and is wrong counts; a bare probe (an app looking for the sign-in) doesn't
                state.login_limiter.fail(lock_key)
            abort(401, "Missing or wrong AI key. Create one in ProAds under Connect your AI.")
        g.ai_client, g.ai_key = found["client_id"], found
        return found["client_id"]

    def ai_read(tool: str, args: dict) -> dict:
        cid = ai_client()
        if tool == "list_businesses":
            if not is_admin(cid):
                abort(403, "Only the ProAds owner's key can list businesses.")
            with state.lock:
                rows = [{"id": r["client_id"], "name": r["name"], "website": r["website"] or ""} for r in state.accounts.overview()]
                rows += [{"id": k, "name": v.get("name") or k, "website": v.get("website") or ""} for k, v in state.clients.items() if k != cid]
            return {"businesses": rows}
        biz = str(args.get("business") or "").strip()
        if biz and biz != cid:                           # the owner looking at another business: reading only, same views the owner sees
            if not is_admin(cid):
                abort(403, "Only the ProAds owner's key can read other businesses.")
            with state.lock:
                known = {r["client_id"] for r in state.accounts.overview()} | set(state.clients)
            if biz not in known:
                abort(404, "Unknown business. Call list_businesses.")
            cid = biz
            g.ai_client = biz
        if tool == "proads_overview":
            data = proads_results_view(cid)
        elif tool == "tiktok_campaigns":
            data = tiktok_live_data(cid, args.get("period") if args.get("period") in ("today", "7", "30", "90") else "30")
        elif tool == "recent_orders":
            data = orders_trace(cid)
        elif tool == "shopify_totals":
            data = shopify_history(cid)
        elif tool == "proads_campaigns":
            with state.lock:
                data = {"campaigns": [{"platform": "meta", "id": l["campaign_id"], "name": l.get("name") or "", "status": l.get("status")}
                                      for l in state.launches.list(cid)] +
                                     [{"platform": "tiktok", "id": l["campaign_id"], "name": l.get("name") or "", "status": l.get("status")}
                                      for l in state.tiktok_launches.list(cid) if l.get("status") != "REMOVED"]}
        else:
            abort(404, "Unknown tool.")
        return data if isinstance(data, dict) else (data.get_json() if hasattr(data, "get_json") else {})

    ai_writes: dict = {}

    def ai_internal(cid: str, view, *a, body=None):
        """Runs one of the app's own routes for this business, so its checks (payment, ownership, minimums) still apply."""
        with flask.test_request_context(method="POST", json=body or {}):
            g.ai_client = cid
            out = view(*a)
        return out.get_json() if hasattr(out, "get_json") else out

    def ai_write(tool: str, args: dict) -> tuple[dict, int]:
        """The only things a full-access AI key may do: plan a campaign, publish it (always paused), pause or resume it. Nothing else
        is reachable: not settings, billing, code, messages or customer details."""
        cid = ai_client()
        key = g.ai_key
        if key["scope"] != "full":
            return {"ok": False, "error": "This key can only read. Make a full-access key in ProAds under Connect your AI."}, 403
        live = tool == "resume_campaign"
        platform = str(args.get("platform") or "")
        if tool in ("pause_campaign", "resume_campaign", "plan_campaign") and platform not in ("tiktok", "meta"):
            return {"ok": False, "error": "Send platform: tiktok or meta."}, 400
        if live and args.get("confirm") is not True:
            return {"ok": False, "error": "Turning a campaign on spends money. Send confirm: true, and only when the person asked for it."}, 400
        now = time.time()
        recent = [t for t in ai_writes.get(cid, []) if now - t < 3600]
        if len(recent) >= 20 or (tool == "plan_campaign" and len([t for t in ai_writes.get(cid + ":plan", []) if now - t < 3600]) >= 8):
            return {"ok": False, "error": "Too many changes in the last hour. Try again later."}, 429
        from werkzeug.exceptions import HTTPException
        where = lambda p_: "TikTok" if p_ == "tiktok" else "Meta"
        try:
            if tool in ("pause_campaign", "resume_campaign"):
                campaign_id = str(args.get("campaign_id") or "")
                if not campaign_id:
                    return {"ok": False, "error": "Send campaign_id from proads_campaigns."}, 400
                view = campaign_tiktok_launch if platform == "tiktok" else campaign_launch
                out = ai_internal(cid, view, cid, campaign_id, body={"action": "live" if live else "pause", "confirm": True})
                name = (out or {}).get("name") or campaign_id
                res = {"ok": True, "platform": platform, "campaign_id": campaign_id, "name": name, "status": "ACTIVE" if live else "PAUSED"}
                text, ref = f"{'turned on' if live else 'paused'} the {where(platform)} campaign \"{name}\".", campaign_id
            elif tool == "plan_campaign":
                try:
                    budget = float(args.get("daily_budget"))
                except (TypeError, ValueError):
                    budget = 0
                if budget <= 0:
                    return {"ok": False, "error": "Send a positive daily_budget."}, 400
                out = ai_internal(cid, campaign_endpoint, cid, body={"platform": platform, "daily_budget": budget, "goal": str(args.get("goal") or "")[:500], "notes": str(args.get("notes") or "")[:1000]})
                plan = out.get("plan") or {}
                res = {"ok": True, "draft_id": out.get("draft_id"), "platform": platform, "name": plan.get("name"), "can_publish": out.get("can_publish"),
                       "placement": out.get("placement"),
                       "ad_groups": [{"name": a_.get("name"), "ads": [x.get("headline") for x in a_.get("ads") or []]} for a_ in (plan.get("ad_sets") or [])][:10],
                       "next": "Nothing was created or spent. Call publish_campaign with this draft_id to create it paused in the ad account."}
                ai_writes[cid + ":plan"] = [t for t in ai_writes.get(cid + ":plan", []) if now - t < 3600] + [now]
                text, ref = f"planned a {where(platform)} campaign \"{plan.get('name') or 'new campaign'}\" (not published).", str(out.get("draft_id"))
            else:                                                       # publish_campaign
                did = str(args.get("draft_id") or "")
                with state.lock:
                    draft = state.drafts.get(cid, did) if did else None
                if not draft or not isinstance(draft.get("plan"), dict):
                    return {"ok": False, "error": "Unknown draft_id. Call plan_campaign first."}, 404
                platform, plan = draft.get("platform") or "meta", draft["plan"]
                sug = (ai_internal(cid, media_suggest, cid, body={"plan": plan}) or {}).get("suggestions") or {}
                need = {f"{i}-{j}" for i, s_ in enumerate([x for x in plan.get("ad_sets") or [] if x.get("ads")]) for j in range(len(s_["ads"]))}
                if not need or need - set(sug):
                    return {"ok": False, "error": f"{len(need - set(sug)) or 'Some'} ads have no approved picture or video yet. Add or approve media in ProAds (Campaigns), then try again."}, 400
                mm = {k: f"media:{sug[k]['id']}" for k in need}
                if platform == "tiktok":
                    row = tiktok_ads_ready(cid)
                    if not row:
                        return {"ok": False, "error": "The TikTok ad account is not connected."}, 400
                    pid = str(args.get("pixel_id") or "")
                    if not pid:
                        with state.lock:
                            sales = (state.tiktok.get(cid) or {}).get("pixel_code")
                        pid = next((p_["pixel_id"] for p_ in tiktok_api.pixels(tt_http(), tt_token(cid, row), row["advertiser_id"]) if p_["code"] == sales), "")
                    if not pid:
                        return {"ok": False, "error": "ProAds could not tell which TikTok Pixel to use. Send pixel_id."}, 400
                    pl = draft.get("placement") or {}
                    body = {"plan": plan, "media": mm, "pixel_id": pid, "draft_id": did, "landing_url": str(args.get("landing_url") or "")}
                    if pl.get("action") == "create_adgroup_in_existing_campaign" and pl.get("campaign_id"):
                        body["existing_campaign_id"] = pl["campaign_id"]
                    out = ai_internal(cid, campaign_publish_tiktok, cid, body=body)
                else:
                    out = ai_internal(cid, campaign_publish, cid, body={"plan": plan, "images": mm, "draft_id": did, "landing_url": str(args.get("landing_url") or "")})
                name = (out or {}).get("name") or plan.get("name") or "campaign"
                res = {"ok": True, "platform": platform, "campaign_id": (out or {}).get("campaign_id"), "name": name, "status": "PAUSED",
                       "next": "Created paused: nothing is spending. Call resume_campaign with confirm true to turn it on, only if the person asks."}
                text, ref = f"published the {where(platform)} campaign \"{name}\" (paused, nothing spending yet).", did
        except HTTPException as e:
            msg = e.description if not getattr(e, "response", None) else (e.response.get_json(silent=True) or {}).get("error")
            return {"ok": False, "error": str(msg or "ProAds could not do that.")[:300]}, e.code or 400
        ai_writes[cid] = recent + [now]
        with state.lock:
            state.activity.log(cid, "ai", f"Your AI \"{key['label']}\" {text}", f"{key['id']}:{tool}:{ref}:{int(now)}")
        log.info("AI key %s %s for %s", key["id"], tool, cid)
        return res, 200

    @flask.get("/ai/openapi.json")
    def ai_openapi():
        return ai_access.openapi(public_base(), write=request.args.get("access") in ("write", "full"))

    @flask.post("/ai/v1/<name>")
    def ai_v1_write(name):
        if name not in {t["name"] for t in ai_access.WRITE_TOOLS}:
            abort(404, "Unknown call.")
        out, code = ai_write(name, request.get_json(silent=True) or {})
        return jsonify(out), code

    @flask.get("/ai/v1/<name>")
    def ai_v1(name):
        tool = {t["path"].rsplit("/", 1)[1]: t["name"] for t in ai_access.TOOLS + ai_access.ADMIN_TOOLS}.get(name)
        if not tool:
            abort(404, "Unknown call.")
        return ai_read(tool, request.args)

    @flask.route("/ai/mcp", methods=["POST", "GET", "DELETE"])
    @flask.route("/ai/mcp/<key>", methods=["POST", "GET", "DELETE"])
    def ai_mcp(key=None):
        """A small MCP server (JSON-RPC over HTTP) with the same three read-only tools, for Claude and other MCP clients."""
        if request.method != "POST":
            return Response(status=405, headers={"Allow": "POST"})
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, 400
        rid, method, params = body.get("id"), body.get("method"), body.get("params") or {}
        ai_client()                                          # every call needs the key
        scope = g.ai_key["scope"]
        if rid is None:                                      # notifications (e.g. notifications/initialized)
            return Response(status=202)

        def ok(result):
            return {"jsonrpc": "2.0", "id": rid, "result": result}
        if method == "initialize":
            return ok({"protocolVersion": params.get("protocolVersion") or "2025-03-26", "capabilities": {"tools": {}},
                       "serverInfo": {"name": "proads", "version": PROADS_VERSION},
                       "instructions": ("Read this business's ProAds results, TikTok campaigns and recent orders. You may also plan and publish campaigns (always created paused) and pause or resume them; "
                                        "resume only when the person asks, with confirm true. You cannot change anything else."
                                        if scope == "full" else "Read-only access to this business's ProAds results, TikTok campaigns and recent orders.")})
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": ai_access.mcp_tools(scope, admin=is_admin(g.ai_key["client_id"]))})
        if method == "tools/call":
            name = str(params.get("name") or "")
            if name not in {t["name"] for t in ai_access.tools_for(scope) + (ai_access.ADMIN_TOOLS if is_admin(g.ai_key["client_id"]) else [])}:
                return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "Unknown tool"}}
            if name in {t["name"] for t in ai_access.WRITE_TOOLS}:
                out, code = ai_write(name, params.get("arguments") or {})
                return ok({"isError": not out.get("ok"), "content": [{"type": "text", "text": json.dumps(out)}]})
            try:
                data = ai_read(name, params.get("arguments") or {})
                return ok({"content": [{"type": "text", "text": json.dumps(data, default=str)[:60000]}]})
            except Exception as e:
                code = getattr(e, "code", 500)
                if code in (401, 429):
                    raise
                return ok({"isError": True, "content": [{"type": "text", "text": f"ProAds couldn't read that ({type(e).__name__})."}]})
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}}


    # ---------- sign-in for AI apps over OAuth (Claude connectors): they get an ordinary AI key, read only or full ----------
    @flask.get("/.well-known/oauth-protected-resource")
    @flask.get("/.well-known/oauth-protected-resource/ai/mcp")
    def oauth_resource():
        return {"resource": public_base() + "/ai/mcp", "authorization_servers": [public_base()], "bearer_methods_supported": ["header"],
                "scopes_supported": ["read", "full"]}

    @flask.get("/.well-known/oauth-authorization-server")
    @flask.get("/.well-known/oauth-authorization-server/ai/mcp")
    def oauth_metadata():
        b = public_base()
        return {"issuer": b, "authorization_endpoint": b + "/oauth/authorize", "token_endpoint": b + "/oauth/token",
                "registration_endpoint": b + "/oauth/register", "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code"], "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"], "scopes_supported": ["read", "full"]}

    @flask.post("/oauth/register")
    def oauth_register():
        body = request.get_json(silent=True) or {}
        with state.lock:
            made = state.oauth.register(str(body.get("client_name") or ""), body.get("redirect_uris"))
        if not made:
            return jsonify({"error": "invalid_redirect_uri", "error_description": "Use https redirect addresses."}), 400
        return jsonify({"client_id": made["client_id"], "client_name": made["name"], "redirect_uris": made["redirect_uris"],
                        "grant_types": ["authorization_code"], "response_types": ["code"], "token_endpoint_auth_method": "none"}), 201

    def oauth_request_ok(src) -> Optional[dict]:
        """The sign-in request an app sent: its registered address, S256 code challenge. Anything off: show an error, never redirect."""
        with state.lock:
            app_ = state.oauth.client(src.get("client_id", ""))
        uri = src.get("redirect_uri", "")
        if not app_ or uri not in app_["redirect_uris"] or not src.get("code_challenge") or src.get("code_challenge_method", "S256") != "S256":
            return None
        return app_

    @flask.get("/oauth/authorize")
    def oauth_authorize():
        a = request.args
        app_ = oauth_request_ok(a) if a.get("response_type") == "code" else None
        if not app_:
            return Response("This sign-in link is not valid. Go back to the app and try connecting again.", status=400, mimetype="text/plain")
        html = oauth_mcp.consent_page({"app": app_["name"], "client_id": app_["client_id"], "redirect_uri": a["redirect_uri"],
                                       "code_challenge": a["code_challenge"], "state": a.get("state", "")})
        resp = Response(html, mimetype="text/html")
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Frame-Options"] = "DENY"
        return resp

    def oauth_business() -> str:
        given = request.headers.get("X-API-Key", "")
        with state.lock:
            cid = state.accounts.session_client(given) if given else None
            viewer = bool(cid) and state.accounts.session_viewer(given)
        if not cid or viewer:
            abort(401, "Sign in to ProAds first.")
        return cid

    @flask.get("/oauth/whoami")
    def oauth_whoami():
        cid = oauth_business()
        return {"name": state.config(cid).get("name") or cid}

    @flask.post("/oauth/approve")
    def oauth_approve():
        cid = oauth_business()
        body = request.get_json(silent=True) or {}
        app_ = oauth_request_ok(body)
        if not app_:
            abort(400, "This sign-in link is not valid. Go back to the app and try again.")
        with state.lock:
            code = state.oauth.issue_code(app_["client_id"], body["redirect_uri"], body["code_challenge"], cid, "full" if body.get("scope") == "full" else "read")
        from urllib.parse import urlencode
        sep = "&" if "?" in body["redirect_uri"] else "?"
        log.info("AI app %s approved by %s (%s)", app_["name"], cid, body.get("scope"))
        return {"redirect": body["redirect_uri"] + sep + urlencode({"code": code, **({"state": body["state"]} if body.get("state") else {})})}

    @flask.post("/oauth/token")
    def oauth_token():
        f = request.form if request.form else (request.get_json(silent=True) or {})
        if f.get("grant_type") != "authorization_code":
            return jsonify({"error": "unsupported_grant_type"}), 400
        with state.lock:
            got = state.oauth.redeem(str(f.get("code") or ""), str(f.get("client_id") or ""), str(f.get("redirect_uri") or ""), str(f.get("code_verifier") or ""))
        if not got:
            return jsonify({"error": "invalid_grant"}), 400
        business, scope, name = got
        label = name[:40]
        with state.lock:
            made = state.ai_keys.create(business, label, scope)
            if not made:                                      # five keys already: the oldest one this same app made makes room
                old = next((k for k in state.ai_keys.list(business) if k["label"] == label), None)
                if old:
                    state.ai_keys.revoke(business, old["id"])
                    made = state.ai_keys.create(business, label, scope)
        if not made:
            return jsonify({"error": "invalid_grant", "error_description": "Too many AI keys. Remove one in ProAds under Connect your AI."}), 400
        resp = jsonify({"access_token": made[1], "token_type": "Bearer", "scope": scope})
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Pragma"] = "no-cache"
        return resp

    @flask.get("/campaign/<client_id>/launches")
    def campaign_launches(client_id):
        state.require_key(client_id)
        sync_launch_status(client_id)
        with state.lock:
            return {"launches": state.launches.list(client_id), "missing": meta_ads.missing()}

    def page(name: str, referrer: str = "no-referrer"):
        resp = send_from_directory(web_page_dir(name), name)
        resp.headers["Cache-Control"] = "no-cache"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = referrer
        return resp

    @flask.get("/")
    def landing():
        """Public page: what ProAds does, prices, who runs it, and free sign-up. The facts are filled in here, on the
        server, so people and AI readers that don't run JavaScript see them too."""
        html = open(os.path.join(web_page_dir("landing.html"), "landing.html"), encoding="utf-8").read()
        esc = lambda v: (str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))
        co, pr = company(), plan_prices()
        fee = billing.fee_percent()
        fee_line = f" + {fee:g}% of the ad spend of campaigns made through ProAds" if fee else ""
        base = "https://" + request.host
        ld = [{"@context": "https://schema.org", "@type": "WebSite", "name": "ProAds", "alternateName": "ProAds by EzDevSoft", "url": base + "/"},
              {"@context": "https://schema.org", "@type": "Organization", "name": "ProAds", "url": base + "/", "logo": base + "/proads-logo.png",
               **({"email": co["email"]} if co["email"] else {})},
              {"@context": "https://schema.org", "@type": "SoftwareApplication", "name": "ProAds", "url": base,
               "applicationCategory": "BusinessApplication", "operatingSystem": "Web",
               "description": "Sends verified paid sales (refunds removed, each sale counted once) from Shopify, Stripe, Tabby, "
                              "Ziina and uploads to Meta and TikTok server-side, and shows what was really paid next to what each platform claims.",
               "offers": [{"@type": "Offer", "name": n, "price": v, "priceCurrency": "AED"} for n, v in
                          (("Free", "0"), ("Pro", pr["pro_amount"]), ("Premium", pr["premium_amount"])) if v]}]
        swaps = {"%%PRICE_FREE%%": "AED 0", "%%PRICE_PRO%%": esc(pr["pro"]), "%%PRICE_PREMIUM%%": esc(pr["premium"]),
                 "%%FEE_LINE%%": esc(fee_line),
                 "%%JSONLD%%": '<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/") + "</script>"}
        with state.lock:
            shown = state.results.list(public_only=True)
        swaps["%%RESULTS%%"] = results.html_section(shown, esc)
        cfg_json = json.dumps(public_config_data(), ensure_ascii=False).replace("</", "<\\/")
        swaps["%%JSONLD%%"] = (f'<script type="application/json" id="pubcfg">{cfg_json}</script>\n'   # no extra request on load
                               f'<link rel="canonical" href="{public_base()}/">\n'                         # one address for Google
                               f'<meta property="og:image" content="{public_base()}/proads-logo-full.png">\n'
                               f'<meta property="og:image:width" content="1000"><meta property="og:image:height" content="1068">\n' + swaps["%%JSONLD%%"])
        for k, v in swaps.items():
            html = html.replace(k, v)
        code = re.sub(r"[^A-Za-z0-9_\-]", "", os.environ.get("GOOGLE_SITE_VERIFICATION", "").replace("google-site-verification=", ""))
        if code:                                         # Google Search Console "HTML tag" ownership check
            html = html.replace("<head>", f'<head>\n<meta name="google-site-verification" content="{code}">', 1)
        resp = flask.response_class(html, mimetype="text/html")
        resp.headers.update({"Cache-Control": "no-cache", "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
                             "Referrer-Policy": "strict-origin-when-cross-origin"})
        return resp

    def plan_prices() -> dict:
        """Plan prices as shown publicly (Stripe holds the real ones; set these to match)."""
        e = lambda k, d: (os.environ.get(k) or d).strip()
        pro, prem = e("PROADS_PRO_PRICE_AED", "299"), e("PROADS_PREMIUM_PRICE_AED", "799")
        return {"pro_amount": pro, "premium_amount": prem, "pro": f"AED {pro}", "premium": f"AED {prem}"}

    @flask.get("/llms.txt")
    def llms_txt():
        """A plain, factual summary for AI assistants and search tools (the llms.txt convention)."""
        co, pr = company(), plan_prices()
        fee = billing.fee_percent()
        lines = [
            "# ProAds", "",
            "> ProAds is web software for online shops and service businesses that advertise on Meta (Facebook, Instagram) and TikTok. "
            "It collects the business's real, paid sales (Shopify, Stripe, Tabby, Ziina, uploaded sales files), removes refunds, "
            "counts each sale once across systems, and sends them to Meta's Conversions API and TikTok's Events API from its server, "
            "so the ad platforms learn from people who really paid. It shows what was really paid next to what each platform claims.", "",
            *([f"- Contact: {co['email']}"] if co["email"] else []),
            f"- Website: https://{request.host}",
            f"- Pricing: Free (AED 0); Pro AED {pr['pro_amount']}/month; Premium AED {pr['premium_amount']}/month"
            + (f"; plus {fee:g}% of the ad spend of campaigns created through ProAds" if fee else "") + ". Card payments by Stripe.",
            "- Data: customer emails and phones are SHA-256 hashed before they are sent to Meta or TikTok; the built-in AI sees totals, "
            "never names, emails or phones; businesses can delete their data at any time.", ""]
        with state.lock:
            shown = state.results.list(public_only=True)
        if shown:
            lines += ["## Results (shared with each business's permission)", "", *results.text_lines(shown), ""]
        lines += [
            "## Pages", "",
            f"- [How fees work](https://{request.host}/fees): plans and the ad spend fee, itemised",
            f"- [Security](https://{request.host}/security): how data is stored and protected",
            f"- [Privacy](https://{request.host}/privacy)", f"- [Terms](https://{request.host}/terms)",
            f"- [About](https://{request.host}/about)", f"- [News](https://{request.host}/news): product updates and guides", ""]
        return flask.response_class("\n".join(lines), mimetype="text/plain")

    @flask.get("/app")
    def web_app():
        """The ProAds web app: sign-in, audit, upload, tracking links, AI assistant."""
        return page("index.html")

    @flask.get("/fees")
    def fees_page():
        return page("fees.html", referrer="strict-origin-when-cross-origin")

    @flask.get("/privacy")
    def privacy():
        return page("privacy.html", referrer="strict-origin-when-cross-origin")

    @flask.get("/terms")
    def terms():
        return page("terms.html", referrer="strict-origin-when-cross-origin")

    @flask.get("/security")
    def security_page():
        return page("security.html", referrer="strict-origin-when-cross-origin")

    # ---------------- ProAds News: public, server-rendered, for Google Top Stories / Discover ----------------
    def html_resp(body: str, ctype: str = "text/html; charset=utf-8", cache: int = 300):
        resp = Response(body, content_type=ctype)
        resp.headers["Cache-Control"] = f"public, max-age={cache}"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return resp

    @flask.get("/news")
    def news_index():
        with state.lock:
            posts = state.news.list()
        return html_resp(news.index_page(public_base(), posts))

    @flask.get("/news/<slug>")
    def news_article(slug):
        with state.lock:
            p = state.news.get(slug)
            more = state.news.list(limit=4)
        if not p:
            abort(404)
        return html_resp(news.article_page(public_base(), p, more))

    @flask.get("/news/<slug>/cover.png")
    def news_cover(slug):
        with state.lock:
            p = state.news.get(slug)
        if not p:
            abort(404)
        return html_resp(news.cover_png(p["title"]), "image/png", cache=86400)

    @flask.get("/news/rss.xml")
    def news_rss():
        with state.lock:
            posts = state.news.list()
        return html_resp(news.rss(public_base(), posts), "application/rss+xml; charset=utf-8")

    @flask.get("/sitemap.xml")
    def sitemap_xml():
        with state.lock:
            posts = state.news.list()
        return html_resp(news.sitemap(public_base(), posts), "application/xml; charset=utf-8")

    @flask.get("/news-sitemap.xml")
    def news_sitemap_xml():
        with state.lock:
            posts = state.news.list()
        return html_resp(news.news_sitemap(public_base(), posts), "application/xml; charset=utf-8")

    @flask.get("/robots.txt")
    def robots_txt():
        b = public_base()
        return html_resp(f"User-agent: *\nAllow: /\nDisallow: /app\nDisallow: /admin/\n\nSitemap: {b}/sitemap.xml\nSitemap: {b}/news-sitemap.xml\n",
                         "text/plain; charset=utf-8", cache=3600)

    @flask.get("/manifest.webmanifest")
    def web_manifest():
        """Lets phones add ProAds to the home screen and open it full screen, like an app."""
        return html_resp(json.dumps({"name": "ProAds", "short_name": "ProAds", "start_url": "/app#/home", "scope": "/",
                                     "display": "standalone", "background_color": "#FAFAF7", "theme_color": "#FAFAF7",
                                     "icons": [{"src": "/proads-logo.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                                               {"src": "/proads-icon-square.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}]}),
                         "application/manifest+json", cache=86400)

    @flask.get("/favicon.ico")
    def favicon():
        """The green ProAds logo: what browsers and Google show next to the site."""
        return send_from_directory(WEB_DIR, "favicon.ico", max_age=7 * 86400, mimetype="image/x-icon")

    @flask.get("/favicon-<int:size>.png")
    def favicon_png(size):
        if size not in (48, 192):
            abort(404)
        return send_from_directory(WEB_DIR, f"favicon-{size}.png", max_age=7 * 86400)

    BRAND = {"shopify.svg": "image/svg+xml", "instagram.svg": "image/svg+xml", "meta.png": "image/png", "facebook.png": "image/png",
             "tiktok.png": "image/png"}

    @flask.get("/brand/<name>")
    def brand_asset(name):
        """Official partner logos (from each company's brand asset pack) used on the homepage flow map."""
        if name not in BRAND:
            abort(404)
        return send_from_directory(os.path.join(WEB_DIR, "brand"), name, max_age=30 * 86400, mimetype=BRAND[name])

    @flask.get("/proads-mark.svg")
    def proads_mark():
        """The cube mark used in page headers."""
        return send_from_directory(WEB_DIR, "proads-mark.svg", max_age=7 * 86400, mimetype="image/svg+xml")

    @flask.get("/proads-icon-square.png")
    def proads_icon_square():
        """Full-bleed icon for phone home screens (the phone rounds the corners)."""
        return send_from_directory(WEB_DIR, "proads-icon-square.png", max_age=7 * 86400)

    @flask.get("/proads-logo-full.png")
    def proads_logo_full():
        """The full logo: cube, name and tagline."""
        return send_from_directory(WEB_DIR, "proads-logo-full.png", max_age=7 * 86400)

    @flask.get("/proads-email-header.png")
    def proads_email_header():
        """The banner at the top of every ProAds email (emails load it from this address)."""
        return send_from_directory(WEB_DIR, "proads-email-header.png", max_age=7 * 86400)

    @flask.get("/proads-logo.png")
    def proads_logo():
        return send_from_directory(WEB_DIR, "proads-logo.png", max_age=86400)

    @flask.get("/admin/<admin_id>/news")
    def admin_news(admin_id):
        require_admin(admin_id)
        with state.lock:
            return {"posts": state.news.list(published_only=False)}

    @flask.post("/admin/<admin_id>/news")
    def admin_news_save(admin_id):
        require_admin(admin_id)
        b = request.get_json(silent=True) or {}
        try:
            with state.lock:
                p = state.news.save(str(b.get("title", "")), str(b.get("summary", "")), str(b.get("body", "")),
                                    str(b.get("author") or "ProAds team")[:60], bool(b.get("published")),
                                    pid=int(b["id"]) if b.get("id") else None)
        except ValueError as e:
            abort(400, str(e))
        if p.get("published") and not b.get("id"):          # a new article published by hand
            news_to_clients(p)
        return {"post": p, "url": f"{public_base()}/news/{p['slug']}"}

    @flask.get("/admin/<admin_id>/results")
    def admin_results(admin_id):
        require_admin(admin_id)
        with state.lock:
            return {"results": state.results.list()}

    @flask.post("/admin/<admin_id>/results")
    def admin_results_save(admin_id):
        """Create or update a result for the website. It shows only when published and approved by the client."""
        require_admin(admin_id)
        b = request.get_json(silent=True) or {}
        try:
            with state.lock:
                r = state.results.save(b, int(b["id"]) if b.get("id") else None)
        except (ValueError, TypeError) as e:
            abort(400, str(e))
        return {"result": r}

    @flask.post("/admin/<admin_id>/results/<int:rid>/delete")
    def admin_results_delete(admin_id, rid):
        require_admin(admin_id)
        with state.lock:
            state.results.delete(rid)
        return {"deleted": True}

    @flask.post("/admin/<admin_id>/news/<int:pid>/delete")
    def admin_news_delete(admin_id, pid):
        require_admin(admin_id)
        with state.lock:
            state.news.delete(pid)
        return {"deleted": True}

    @flask.post("/admin/<admin_id>/news/auto-test")
    def admin_news_auto_test(admin_id):
        """Runs the automatic Tuesday/Friday writer right now; the article is saved as a draft to look at."""
        require_admin(admin_id)
        try:
            return {"post": state.news_auto(test=True)}
        except Exception as e:
            abort(502, f"The automatic article failed: {str(e)[:200]}")

    @flask.post("/admin/<admin_id>/news/draft")
    def admin_news_draft(admin_id):
        """AI writes a draft from a topic; it is saved unpublished so a person checks the facts first."""
        require_admin(admin_id)
        topic = str((request.get_json(silent=True) or {}).get("topic", "")).strip()[:300]
        if not topic:
            abort(400, "Write a topic, e.g. 'Why refunds confuse TikTok's algorithm'.")
        ai = state.ai or MetaAI()
        if not ai.available:
            abort(400, "No AI is set up on the server.")
        try:
            reply = ai.chat("campaign_builder", [
                {"role": "developer", "content": "You write short, useful news-style articles for ProAds (ads software by EzDevSoft, UAE) "
                 "that help small online businesses with TikTok, Meta and Google ads and tracking. Plain English, short sentences, "
                 "no hype. NEVER invent statistics, prices, quotes, customer names or results; if a number is needed, describe it "
                 "in words or say it varies. Only state platform rules you are sure of. End with one practical takeaway. "
                 "Format: '## ' headings, '- ' bullets, **bold**. 400-700 words. Reply only with JSON "
                 "{\"title\": str (max 90 chars), \"summary\": str (max 170 chars), \"body\": str}."},
                {"role": "user", "content": topic}], max_completion_tokens=4000)
            t = reply.text
            j = json.loads(t[t.find("{"):t.rfind("}") + 1])
            with state.lock:
                p = state.news.save(str(j["title"])[:110], str(j.get("summary", ""))[:200], str(j["body"]), "ProAds team", False)
        except (KeyError, ValueError) as e:
            abort(502, f"The AI's draft couldn't be read ({e}). Try again.")
        except (PermissionError, RuntimeError) as e:
            abort(502, str(e))
        return {"post": p}

    @flask.get("/about")
    def about():
        return page("about.html", referrer="strict-origin-when-cross-origin")

    @flask.get("/.well-known/security.txt")
    def security_txt():
        email = company()["email"]
        body = (f"Contact: mailto:{email}\n" if email else "") + \
            f"Expires: {time.strftime('%Y-12-31T00:00:00Z', time.gmtime(time.time() + 300 * 86400))}\n" \
            "Preferred-Languages: en, ar\nPolicy: https://" + request.host + "/security\n"
        return flask.response_class(body, mimetype="text/plain")

    def company() -> dict:
        """Who runs ProAds, from the server settings (shown on About, Terms, Security and the footer)."""
        e = lambda k, d="": os.environ.get(k, d).strip()
        return {"name": e("PROADS_COMPANY_NAME", "EzDevSoft"), "legal_name": e("PROADS_COMPANY_LEGAL_NAME", e("PROADS_COMPANY_NAME", "EzDevSoft")),
                "trade_license": e("PROADS_TRADE_LICENSE"), "address": e("PROADS_COMPANY_ADDRESS"),
                "email": e("PROADS_CONTACT_EMAIL"), "phone": e("PROADS_COMPANY_PHONE"),
                "website": e("PROADS_COMPANY_WEBSITE", "https://ezdevsoft.net"), "city": e("PROADS_COMPANY_CITY", "Abu Dhabi, UAE")}

    @flask.get("/public-config")
    def public_config():
        """Values the public pages need: the Pixel ID (public by nature) and contact email."""
        return public_config_data(full=True)       # About, Terms, Privacy and Security name the operator

    def public_config_data(full: bool = False) -> dict:
        # Cloudflare (in front of the site) says which country the visitor is in: the page picks its language from it
        country = (request.headers.get("CF-IPCountry") or "").strip().upper()
        co = company()                         # the home page only needs name, website and city: no legal name or licence
        return {"version": PROADS_VERSION, "pixel_id": growth.pixel_id(), "tiktok_pixel": tiktok.proads_settings()["pixel"],
                "company": co if full else {k: co[k] for k in ("name", "website", "city")}, "contact": os.environ.get("PROADS_CONTACT_EMAIL", ""),
                "sign_in": social.configured(),
                "google_source": news.google_source_on(),
                "country": country if len(country) == 2 and country.isalpha() and country not in ("XX", "T1") else ""}

    def client_ip() -> str:
        return (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[-1].strip()

    @flask.post("/auth/signup")
    def signup():
        body = request.get_json(silent=True) or {}
        ip_key = f"signup:{client_ip()}"
        if state.signup_limiter.locked_for(ip_key):
            abort(429, "Too many sign-ups from this connection. Please try again later.")
        clean, errors = validate_signup(body)
        if errors:
            return jsonify({"errors": errors}), 400
        if state.accounts.by_email(clean["email"]):
            return jsonify({"errors": ["An account with this email already exists. Sign in instead."]}), 409
        ctx = growth.capture_context(body, request.headers, request.remote_addr)
        # which campaign/ad brought them: from the tags kept on the first visit, or the sign-up page's own address
        from urllib.parse import parse_qsl, urlparse
        raw_utm = body.get("utm") if isinstance(body.get("utm"), dict) else {}
        from_url = dict(parse_qsl(urlparse(str(body.get("source_url") or "")).query))
        utm = {k: str(raw_utm.get(k) or from_url.get(k) or "")[:120] for k in
               ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")}
        utm = {k: v for k, v in utm.items() if v}
        ref = affiliates.clean_code(raw_utm.get("ref") or from_url.get("ref") or "")
        with state.lock:
            cid = state.accounts.create(clean, set(state.clients), json.dumps(ctx) if ctx else "")
            if utm:
                state.accounts.set_attribution(cid, utm)
            if ref:
                state.partners.refer(cid, ref)
            token = state.accounts.new_session(cid)
        state.signup_limiter.fail(ip_key)              # counts sign-ups per connection
        event_id = f"signup:{cid}"
        if ctx:
            state.emit_growth(growth.build_event("CompleteRegistration", state.accounts.get(cid), ctx, event_id))
        log.info("new account %s", cid)
        mail_bg(cid, "welcome", {})
        admin_note(f"New sign-up: {clean['name']}", [f"Business: {clean['name']}", f"Email: {clean.get('email', '')}",
                                                    f"Phone: {clean.get('phone', '')}", f"Account: {cid}"])
        return {"client_id": cid, "token": token, "event_id": event_id, "name": clean["name"]}

    # ---------------- sign in with Google, Apple or Facebook ----------------
    BIND_COOKIE = "proads_oauth"

    def oauth_redirect_uri(provider: str) -> str:
        return f"{public_base()}/auth/oauth/{provider}/callback"

    def oauth_fail(msg: str):
        from urllib.parse import quote
        return redirect("/app#/signin?oauth_error=" + quote(msg))

    @flask.get("/auth/oauth/<provider>/start")
    def oauth_start(provider):
        if provider not in social.configured():
            abort(404, "This sign-in option isn't set up.")
        a = request.args
        intent = "signup" if a.get("intent") == "signup" else "signin"
        ads = a.get("ads") == "1"
        ctx = growth.capture_context({"ads_consent": ads, "fbp": a.get("fbp", ""), "fbc": a.get("fbc", ""),
                                      "fbclid": a.get("fbclid", ""), "ttclid": a.get("ttclid", ""), "ttp": a.get("ttp", ""),
                                      "source_url": a.get("source_url", "")},
                                     request.headers, request.remote_addr) if ads else None
        try:
            raw = json.loads(a.get("utm") or "{}")
        except ValueError:
            raw = {}
        utm = {k: str(raw.get(k) or "")[:120] for k in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term", "ref")
               if isinstance(raw, dict) and raw.get(k)}
        with state.lock:
            st = state.social.new_state(provider, intent, {"ctx": ctx, "utm": utm})
        resp = redirect(social.auth_url(provider, oauth_redirect_uri(provider), st["state"], st["nonce"], st["verifier"]))
        secure = request.is_secure or request.headers.get("X-Forwarded-Proto", "") == "https"
        # SameSite=None so Apple's cross-site form post still carries it; HttpOnly, only sent to /auth/oauth
        resp.set_cookie(BIND_COOKIE, st["bind"], max_age=social.STATE_TTL, httponly=True, secure=secure,
                        samesite="None" if secure else "Lax", path="/auth/oauth")
        return resp

    @flask.route("/auth/oauth/<provider>/callback", methods=["GET", "POST"])
    def oauth_callback(provider):
        src = request.form if request.method == "POST" else request.args
        if src.get("error"):
            return oauth_fail("Sign-in was cancelled." if src.get("error") in ("access_denied", "user_cancelled_authorize")
                              else "The sign-in provider returned an error. Please try again.")
        with state.lock:
            st = state.social.take_state(src.get("state", ""), provider, request.cookies.get(BIND_COOKIE))
        if not st:
            return oauth_fail("That sign-in link expired or was opened in another browser. Please try again.")
        try:
            http = state.social_http
            if http is None:
                import requests as http
            who = social.identity(provider, http, src.get("code", ""), oauth_redirect_uri(provider),
                                  st["nonce"], st["verifier"], apple_user=src.get("user"))
        except social.SocialError as e:
            return oauth_fail(str(e))
        except Exception as e:
            log.warning("%s sign-in failed: %s", provider, e)
            return oauth_fail("Couldn't reach the sign-in provider. Please try again.")
        if not who["subject"]:
            return oauth_fail("The sign-in provider didn't identify you. Please try again.")
        with state.lock:
            cid = state.social.client_for(provider, who["subject"])
            if cid and not state.accounts.get(cid):
                cid = None                            # the account was deleted
            if not cid and who["email"]:
                acct = state.accounts.by_email(who["email"])
                if acct and who["email_verified"]:
                    cid = acct["client_id"]
                    state.social.link(provider, who["subject"], cid, who["email"])
                    log.info("linked %s sign-in to %s", provider, cid)
                elif acct:
                    return oauth_fail("An account with this email exists, but the provider hasn't verified the email. "
                                      "Sign in with your password instead.")
            if cid:
                code = state.social.new_code("session", {"client_id": cid}, social.CODE_TTL)
        if cid:
            resp = redirect("/app#/home?login_code=" + code)
        else:
            if not who["email"] or not who["email_verified"]:
                return oauth_fail("We need a verified email address to create your account. Try another option or "
                                  "sign up with your email.")
            with state.lock:
                code = state.social.new_code("pending", {"who": who, "ctx": st["extra"].get("ctx"),
                                                         "utm": st["extra"].get("utm") or {}}, social.PENDING_TTL)
            resp = redirect("/?finish=" + code + "#signup")
        resp.delete_cookie(BIND_COOKIE, path="/auth/oauth")
        return resp

    @flask.post("/auth/oauth/exchange")
    def oauth_exchange():
        """The app swaps its one-time code for a session (never a session token in a URL)."""
        code = str((request.get_json(silent=True) or {}).get("code") or "")
        with state.lock:
            got = state.social.take_code(code, "session")
            if not got:
                abort(401, "That sign-in expired. Please sign in again.")
            token = state.accounts.new_session(got["client_id"])
        return {"client_id": got["client_id"], "token": token}

    @flask.get("/auth/oauth/pending")
    def oauth_pending():
        with state.lock:
            got = state.social.peek_code(request.args.get("code", ""), "pending")
        if not got:
            abort(404, "This sign-up link expired. Please start again.")
        return {"email": got["who"]["email"], "name": got["who"]["name"], "provider": got["who"]["provider"]}

    @flask.post("/auth/oauth/finish")
    def oauth_finish():
        """New account from a Google/Apple/Facebook sign-in: business details and terms, then the account."""
        body = request.get_json(silent=True) or {}
        ip_key = f"signup:{client_ip()}"
        if state.signup_limiter.locked_for(ip_key):
            abort(429, "Too many sign-ups from this connection. Please try again later.")
        with state.lock:
            got = state.social.peek_code(str(body.get("code") or ""), "pending")
        if not got:
            abort(404, "This sign-up link expired. Please start again.")
        who = got["who"]
        clean, errors = validate_signup({**body, "email": who["email"], "password": secrets.token_urlsafe(24)})
        if errors:
            return jsonify({"errors": errors}), 400
        ctx = got.get("ctx")
        with state.lock:
            if not state.social.take_code(str(body.get("code") or ""), "pending"):
                abort(404, "This sign-up link expired. Please start again.")
            existing = state.accounts.by_email(who["email"])
            if existing:                              # created in another tab meanwhile: link instead of duplicating
                cid = existing["client_id"]
                state.social.link(who["provider"], who["subject"], cid, who["email"])
                token = state.accounts.new_session(cid)
                return {"client_id": cid, "token": token, "event_id": None, "name": existing["name"]}
            cid = state.accounts.create(clean, set(state.clients), json.dumps(ctx) if ctx else "")
            state.accounts.mark_no_password(cid)
            state.social.link(who["provider"], who["subject"], cid, who["email"])
            if got.get("utm"):
                state.accounts.set_attribution(cid, {k: v for k, v in got["utm"].items() if k != "ref"})
                if got["utm"].get("ref"):
                    state.partners.refer(cid, got["utm"]["ref"])
            token = state.accounts.new_session(cid)
        state.signup_limiter.fail(ip_key)
        event_id = f"signup:{cid}"
        if ctx:
            state.emit_growth(growth.build_event("CompleteRegistration", state.accounts.get(cid), ctx, event_id))
        log.info("new account %s via %s", cid, who["provider"])
        return {"client_id": cid, "token": token, "event_id": event_id if ctx else None, "name": clean["name"],
                "ads": bool(ctx)}

    @flask.post("/auth/login")
    def login():
        """Email + password (self-serve accounts) or business ID + access key (server settings)."""
        body = request.get_json(silent=True) or {}
        who = (body.get("login") or "").strip()
        secret = body.get("password") or ""
        lock_key = f"login:{who.lower()}"
        wait = state.login_limiter.locked_for(lock_key)
        if wait:
            abort(429, f"Too many wrong attempts. Try again in {wait // 60 + 1} minutes.")
        cid = None
        if "@" in who:
            acct = state.accounts.by_email(who)
            if acct and check_password(secret, acct["pw_hash"]):
                cid = acct["client_id"]
            elif not acct:
                check_password(secret, _DUMMY_HASH)     # same timing whether or not the email exists
        else:
            cfg = state.clients.get(who)
            if cfg and cfg.get("api_key") and hmac.compare_digest(cfg["api_key"], secret):
                cid = who
        if not cid:
            state.login_limiter.fail(lock_key)
            abort(401, "Wrong email/ID or password")
        state.login_limiter.clear(lock_key)
        with state.lock:
            token = state.accounts.new_session(cid)
        return {"client_id": cid, "token": token}

    @flask.get("/data-deletion")
    def data_deletion():
        return page("data-deletion.html", referrer="strict-origin-when-cross-origin")

    @flask.post("/account/delete/<client_id>")
    def delete_account(client_id):
        """Self-serve: delete the account and all its data. Needs the session and the password again."""
        state.require_key(client_id)
        acct = state.accounts.get(client_id)
        if not acct:
            abort(400, "This business is managed in the server settings; delete it there")
        body = request.get_json(silent=True) or {}
        lock_key = f"login:{acct['email']}"
        if state.login_limiter.locked_for(lock_key):
            abort(429, "Too many wrong attempts. Try again later.")
        if state.accounts.has_password(client_id):
            if not check_password(body.get("password") or "", acct["pw_hash"]):
                state.login_limiter.fail(lock_key)
                abort(401, "Wrong password")
        elif (body.get("confirm_email") or "").strip().lower() != acct["email"]:
            state.login_limiter.fail(lock_key)       # signed up with Google/Apple/Facebook: type the email to confirm
            abort(401, "Type your account's email address to confirm")
        with state.lock:
            counts = state.accounts.delete_everything(client_id)
            state.learnings.forget(client_id)
            state.learnings.forget(client_id + ":archived")
            for cache in (state.engines, state.posts, state.trained_at):
                cache.pop(client_id, None)
        log.info("account %s deleted by its owner: %s", client_id, counts)
        return {"deleted": True}

    # ---------------- password reset ----------------
    def public_base() -> str:
        configured = os.environ.get("PROADS_PUBLIC_URL", "").strip().rstrip("/")
        if configured and "ezdevsoft" not in configured:
            return configured
        if configured:
            return "https://proads.procap.dev"
        proto = request.headers.get("X-Forwarded-Proto", request.scheme)
        return f"{proto}://{request.host}"

    def reset_link(token: str) -> str:
        return f"{public_base()}/app#/reset?token={token}"     # after '#', so it never reaches server logs

    @flask.post("/auth/forgot")
    def forgot_password():
        """Same answer whether or not the email has an account, so nobody can probe emails."""
        email = ((request.get_json(silent=True) or {}).get("email") or "").strip().lower()
        if not mailer.available():
            contact = os.environ.get("PROADS_CONTACT_EMAIL", "")
            return {"sent": False, "message": "Password reset by email isn't switched on yet. "
                    + (f"Email {contact} and we'll help you." if contact else "Please contact us and we'll help you.")}
        key = f"forgot:{email}"
        if email and not state.signup_limiter.locked_for(key):
            state.signup_limiter.fail(key)              # at most 10 reset emails per address per hour
            acct = state.accounts.by_email(email)
            if acct:
                with state.lock:
                    token = state.accounts.new_reset(acct["client_id"])
                link = reset_link(token)
                threading.Thread(target=mailer.send, daemon=True, args=(acct["email"], "Reset your ProAds password",
                    f"Hi {acct['name']},\n\nSomeone asked to reset the password for your ProAds account. "
                    f"If it was you, open this link within one hour:\n\n{link}\n\n"
                    "If it wasn't you, ignore this email. Your password stays the same.\n\nProAds")).start()
        return {"sent": True, "message": "If that email has a ProAds account, a reset link is on its way. "
                                         "It works for one hour."}

    @flask.post("/auth/reset")
    def reset_password():
        body = request.get_json(silent=True) or {}
        password = body.get("password") or ""
        if len(password) < 10:
            abort(400, "Use a password of at least 10 characters")
        with state.lock:
            cid = state.accounts.use_reset(body.get("token") or "")
            if not cid or not state.accounts.get(cid):
                abort(400, "This reset link has expired or was already used. Ask for a new one.")
            state.accounts.set_password(cid, password)
            token = state.accounts.new_session(cid)
        acct = state.accounts.get(cid)
        state.login_limiter.clear(f"login:{acct['email']}")
        log.info("password reset for %s", cid)
        return {"client_id": cid, "token": token}

    # ---------------- admin ----------------
    def is_admin(client_id: str) -> bool:
        """Only businesses from the server settings can be admins: set "admin": true there,
        or list their IDs in PROADS_ADMINS (default: pro)."""
        cfg = state.clients.get(client_id)
        if cfg is None:
            return False
        admins = {x.strip() for x in os.environ.get("PROADS_ADMINS", "pro").split(",") if x.strip()}
        return bool(cfg.get("admin")) or client_id in admins

    def require_admin(admin_id: str) -> None:
        state.require_key(admin_id)
        if not is_admin(admin_id):
            abort(403, "admins only")

    @flask.get("/admin/<admin_id>/accounts")
    def admin_accounts(admin_id):
        require_admin(admin_id)
        with state.lock:
            rows = state.accounts.overview()
            for r in rows:                                  # the ad test end as stored, so the admin sees what's real
                acc = state.billing.ads_access(r["client_id"])
                r["ads_trial_ends"] = acc["trial_ends"] if not acc["plan"] else None
        week_ago = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 7 * 86400))
        return {"accounts": rows, "email_on": mailer.available(), "totals": {
            "accounts": len(rows), "activated": sum(1 for r in rows if r["activated_at"]),
            "new_this_week": sum(1 for r in rows if r["created_at"] >= week_ago),
            "with_shopify": sum(1 for r in rows if r["shopify"]), "with_whatsapp": sum(1 for r in rows if r["wa_chats"]),
            "with_facebook": sum(1 for r in rows if r["facebook"]),
            "paying": sum(1 for r in rows if r["plan"] in billing.ACTIVE),
            "live_campaigns": sum(r["live_campaigns"] for r in rows),
            "lessons_from": state.learnings.count()}}

    @flask.get("/admin/<admin_id>/setup")
    def admin_setup(admin_id):
        """What's switched on, read from the server settings. Never returns secret values."""
        require_admin(admin_id)
        env = os.environ.get
        g = growth.settings()
        wa = whatsapp.settings()
        key = str(state.clients.get(admin_id, {}).get("api_key", ""))
        db = env("PAYSIGNAL_DB", "paysignal.db")
        items = [
            ("Your password is strong", len(key) >= 16 and not key.isalpha(),
             "Use 16+ characters with numbers: edit api_key in PAYSIGNAL_CLIENTS."),
            ("Data saved on the permanent disk", db.startswith("/var/data/"),
             "Set PAYSIGNAL_DB to /var/data/paysignal.db, or data is lost on every deploy."),
            ("Website address set", bool(env("PROADS_PUBLIC_URL")),
             "Set PROADS_PUBLIC_URL to https://proads.procap.dev."),
            ("Contact email on privacy pages", bool(env("PROADS_CONTACT_EMAIL")),
             "Set PROADS_CONTACT_EMAIL, e.g. admin@ezdevsoft.net."),
            ("Password reset emails", mailer.available(),
             "Set SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM (Zoho)."),
            ("Tracking for your own ads", bool(g["dataset_id"] and g["token"]),
             "Set PROADS_META_DATASET_ID and PROADS_META_TOKEN from Meta Events Manager."),
            ("Meta AI (assistant, campaigns, summaries)", (state.ai or MetaAI()).available,
             "Set MODEL_API_KEY from dev.meta.ai (billing must be active)."),
            ("WhatsApp chats from ads", bool(wa["app_secret"] and wa["verify_token"]),
             "Set META_APP_SECRET and PROADS_WHATSAPP_VERIFY_TOKEN, then the webhook in Meta."),
            ("Your own ads can be published", state.ads_settings(admin_id, True) is not None,
             "Connect your own Facebook in Connect (easiest), or set PROADS_AD_ACCOUNT_ID, "
             "PROADS_PAGE_ID and PROADS_ADS_TOKEN."),
            ("Clients can connect Facebook & Instagram", meta_connect.available(),
             "Set META_APP_ID, META_APP_SECRET, META_LOGIN_CONFIG_ID and PROADS_SECRET_KEY (Facebook Login for Business)."),
            ("Paid plans (Stripe)", billing.available(),
             "Set PROADS_STRIPE_SECRET_KEY, PROADS_STRIPE_PRICE_ID and PROADS_STRIPE_WEBHOOK_SECRET (+ PROADS_SPEND_FEE_PERCENT)."),
            ("Connect Shopify button", shopify_app.available(),
             "Optional: SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET, PROADS_SECRET_KEY."),
        ]
        if g["dataset_id"] and g["token"]:
            items.insert(6, ("Ad tracking out of test mode", not g["test_code"],
                             "Remove PROADS_META_TEST_CODE once events show in Test events."))
        return {"items": [{"label": l, "done": bool(d), "how": h} for l, d, h in items]}

    @flask.post("/admin/<admin_id>/companies")
    def admin_add_company(admin_id):
        """Add a client company by hand (e.g. one you already work with). Optionally move the sales,
        posts and tracking codes sitting in your own account into it. The owner gets a link to set a password."""
        require_admin(admin_id)
        b = request.get_json(silent=True) or {}
        clean, errors = validate_signup({**b, "password": secrets.token_urlsafe(18), "terms": True})
        if errors:
            abort(400, "; ".join(errors))
        if state.accounts.by_email(clean["email"]):
            abort(409, "An account with that email already exists")
        moved = {"sales": 0, "posts": 0, "codes": 0}
        with state.lock:
            cid = state.accounts.create(clean, reserved=set(state.clients))
            if b.get("move_data"):
                db = state.store.db
                rows = db.execute("SELECT source, external_id, kind, amount, currency, occurred_at, customer_key, refund_of,"
                                  " data, sent_to_meta FROM payments WHERE client_id=?", (admin_id,)).fetchall()
                for r in rows:
                    d = json.loads(r[8]); d["client_id"] = cid
                    db.execute("INSERT OR IGNORE INTO payments (client_id, source, external_id, kind, amount, currency,"
                               " occurred_at, customer_key, refund_of, data, sent_to_meta) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                               (cid, *r[:8], json.dumps(d), r[9]))
                db.execute("DELETE FROM payments WHERE client_id=?", (admin_id,))
                moved["sales"] = len(rows)
                moved["posts"] = db.execute("UPDATE posts SET client_id=? WHERE client_id=?", (cid, admin_id)).rowcount
                moved["codes"] = db.execute("UPDATE promo_codes SET client_id=? WHERE client_id=?", (cid, admin_id)).rowcount
                db.commit()
                for cache in (state.engines, state.posts, state.trained_at):
                    cache.pop(admin_id, None)
                if moved["sales"] or moved["posts"]:
                    state.accounts.mark_activated(cid)
            token = state.accounts.new_reset(cid)
        log.info("admin %s added company %s (moved %s)", admin_id, cid, moved)
        return {"client_id": cid, "moved": moved, "link": reset_link(token), "expires_in_minutes": 60}

    @flask.get("/admin/<admin_id>/businesses")
    def admin_businesses(admin_id):
        """Every registered business, for the admin's business switcher."""
        require_admin(admin_id)
        with state.lock:
            rows = state.accounts.businesses()
        return {"businesses": [{"client_id": c, "name": n} for c, n in rows if not is_admin(c)]}

    @flask.post("/admin/<admin_id>/view-as/<client_id>")
    def admin_view_as(admin_id, client_id):
        """A 2-hour, view-only sign-in to a registered business, so the admin can look around as they see it."""
        require_admin(admin_id)
        if state.accounts.session_viewer(request.headers.get("X-API-Key", "")):
            abort(403, "Switch back to your own account first.")
        if is_admin(client_id) or not state.accounts.get(client_id):
            abort(404, "No such business")
        with state.lock:
            token = state.accounts.new_session(client_id, viewer=admin_id)
            name = state.config(client_id).get("name", client_id)
        log.info("admin %s opened %s (view only)", admin_id, client_id)
        return {"client_id": client_id, "name": name, "token": token}

    @flask.post("/admin/<admin_id>/reset-link/<client_id>")
    def admin_reset_link(admin_id, client_id):
        """A one-hour reset link the admin can send by WhatsApp when email isn't set up."""
        require_admin(admin_id)
        if not state.accounts.get(client_id):
            abort(404, "unknown account")
        with state.lock:
            token = state.accounts.new_reset(client_id)
        log.info("admin %s made a reset link for %s", admin_id, client_id)
        return {"link": reset_link(token), "expires_in_minutes": 60}

    def email_ads_extended(client_id: str, base: str) -> None:
        """Tell the business its ad access was extended, with the new end time."""
        try:
            if not mailer.available() or is_admin(client_id):
                return
            with state.lock:
                acc = state.billing.ads_access(client_id)
            if acc.get("plan") or not acc.get("trial_ends"):
                return
            cfg = state.config(client_id)
            acct = state.accounts.get(client_id)
            email = (acct or {}).get("email") or cfg.get("email")
            if not email:
                return
            ends = datetime.fromtimestamp(acc["trial_ends"], ZoneInfo(cfg.get("timezone") or "Asia/Dubai")).strftime("%d %b %Y, %H:%M")
            name = cfg.get("name") or (acct or {}).get("business") or client_id
            subject, text, page = trial_mail.render("extended", name, plan_prices(), f"{billing.fee_percent():g}%", base, ends=ends)
            ok, why = mailer.send_checked(email, subject, text, page)
            if not ok:
                log.warning("ad-access extended email to %s not sent: %s", client_id, why)
        except Exception:
            log.exception("ad-access extended email failed for %s", client_id)

    @flask.post("/admin/<admin_id>/ads-trial/<client_id>")
    def admin_ads_trial(admin_id, client_id):
        """Give a business extra days of the free ad test (1 by default, up to 30), and email them."""
        require_admin(admin_id)
        if state.clients.get(client_id) is None and not state.accounts.get(client_id):
            abort(404, "unknown account")
        try:
            days = float((request.get_json(silent=True) or {}).get("days", 1))
        except (TypeError, ValueError):
            abort(400, "days must be a number")
        with state.lock:
            a = state.billing.extend_ads_trial(client_id, days)
        log.info("admin %s gave %s %.1f more ad-test days", admin_id, client_id, days)
        threading.Thread(target=email_ads_extended, args=(client_id, public_base()), daemon=True).start()
        return a

    @flask.get("/admin/<admin_id>/campaign-log/<client_id>")
    def admin_campaign_log(admin_id, client_id):
        """A JSON file of one business's TikTok campaign history as ProAds holds it: daily spend / impressions / clicks
        per ad, which clicks became paid orders (counts), what was sent to TikTok, every campaign ProAds built (its plan,
        reasoning and stop rules) and its launches. No customer names, emails, phones, order numbers or tokens."""
        require_admin(admin_id)
        if state.clients.get(client_id) is None and not state.accounts.get(client_id):
            abort(404, "unknown account")
        db = state.store.db
        with state.lock:
            cfg = state.config(client_id)
            ads = [dict(zip(("day", "campaign", "campaign_id", "ad_group", "ad_name", "ad_id", "spend", "impressions", "clicks"), r))
                   for r in db.execute("SELECT day, campaign, campaign_id, ad_group, ad_name, ad_id, spend, impressions, clicks"
                                       " FROM tiktok_spend WHERE client_id=? ORDER BY day, campaign, ad_name", (client_id,))]
            eng = state.engine(client_id)
            purchases = eng.store.purchases(client_id)
            sent = db.execute("SELECT sent_at, status, reason FROM tiktok_delivered WHERE client_id=? AND event_id NOT LIKE '%refund%'"
                              " ORDER BY sent_at", (client_id,)).fetchall()
            drafts = db.execute("SELECT data, campaign_id, created_at FROM campaign_drafts WHERE client_id=? ORDER BY created_at",
                                (client_id,)).fetchall()
            launches = db.execute("SELECT campaign_id, data, status, created_at FROM tiktok_launches WHERE client_id=? ORDER BY created_at",
                                  (client_id,)).fetchall()
        totals = {}
        for a in ads:
            t = totals.setdefault(a["campaign"] or a["campaign_id"] or "?", {"spend": 0.0, "impressions": 0, "clicks": 0, "days": set()})
            t["spend"] += a["spend"] or 0; t["impressions"] += a["impressions"] or 0; t["clicks"] += a["clicks"] or 0; t["days"].add(a["day"])
        totals = {k: {"spend": round(v["spend"], 2), "impressions": v["impressions"], "clicks": v["clicks"],
                      "from": min(v["days"]), "to": max(v["days"])} for k, v in totals.items()}
        day_ = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
        click_orders = {}
        for p in purchases:
            if p.ttclid and p.amount - eng.store.refunded_amount(client_id, p.external_id) > 0.005:
                d = p.occurred_at.strftime("%Y-%m-%d")
                click_orders[d] = click_orders.get(d, 0) + 1
        by_day, reasons = {}, {}
        for ts, st, reason in sent:
            row = by_day.setdefault(day_(ts), {"sent": 0, "accepted": 0, "rejected": 0})
            row["sent"] += 1
            row["accepted" if st == "accepted" else "rejected"] += 1
            if st != "accepted":
                reasons[str(reason or st)[:160]] = reasons.get(str(reason or st)[:160], 0) + 1
        built = []
        for data, camp, created in drafts:
            r = json.loads(data or "{}")
            pl = r.get("plan") or {}
            built.append({"built_at": created, "published_campaign_id": camp, "platform": pl.get("platform") or "meta",
                          "name": pl.get("name"), "daily_budget": pl.get("daily_budget"), "currency": pl.get("currency"),
                          "optimization": pl.get("optimization"), "targeting": pl.get("targeting"), "why": pl.get("rationale"),
                          "ad_groups": [{"name": a.get("name"), "audience": a.get("audience"), "budget_share": a.get("budget_share"),
                                         "ads": [{k: ad.get(k) for k in ("hook", "headline", "primary_text", "video_brief", "why", "source_post_id")}
                                                 for ad in a.get("ads") or []]} for a in pl.get("ad_sets") or []],
                          "tests": pl.get("tests"), "stop_rules": pl.get("kill_rules"), "what_to_watch": pl.get("what_to_watch"),
                          "checks": r.get("problems") or [], "notes": r.get("notes") or [], "ai_model": r.get("model")})
        launched = []
        for camp, data, st, created in launches:
            d = json.loads(data or "{}")
            launched.append({"campaign_id": camp, "name": d.get("name"), "status_now": st,
                             "created": datetime.fromtimestamp(created, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if created else None,
                             "event": d.get("event"), "pixel_id": d.get("pixel_id"),
                             "ad_groups": [{k: g.get(k) for k in ("id", "name", "budget")} for g in d.get("adgroups") or []]})
        try:
            alerts_now = health_alerts(client_id)
        except Exception:
            alerts_now = []
        out = {
            "business": cfg.get("name") or client_id, "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "how_to_read": [
                "Clicks are stored as TikTok reports them: totals per ad per day (tiktok_ads_daily). TikTok doesn't give "
                "advertisers the person behind each click; a single click is only known when that person buys, through the "
                "TikTok click id on the order (clicks_that_became_paid_orders).",
                "What ProAds does with these numbers: shows them on Home and the TikTok card, gives them to the campaign "
                "builder when it writes the next campaign (tiktok_ads_last_90_days), and raises alerts (fewer than 3 ads, "
                "tired ads, spend with no paid orders).",
                "What ProAds changes in TikTok: it creates campaigns (paused) from the builder and turns them on or off only "
                "when someone presses the button. It never edits budgets, audiences or ads by itself.",
                "Removed from this file: customer names, emails, phones, addresses, order numbers, access tokens and keys."],
            "tiktok_totals_by_campaign": totals,
            "tiktok_ads_daily": ads,
            "clicks_that_became_paid_orders": click_orders,
            "sent_to_tiktok_by_day": by_day, "tiktok_rejection_reasons": reasons,
            "campaigns_built_in_proads": built, "campaigns_launched_from_proads": launched,
            "alerts_now": alerts_now,
        }
        body = json.dumps(out, ensure_ascii=False, indent=2, default=str)
        for k in ("@",):                                      # last guard: no email addresses can slip through free text
            body = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "[email removed]", body)
        name = re.sub(r"[^a-z0-9-]", "", (cfg.get("name") or client_id).lower().replace(" ", "-"))[:40] or "business"
        return Response(body, mimetype="application/json",
                        headers={"Content-Disposition": f'attachment; filename="proads-campaign-log-{name}.json"', "Cache-Control": "no-store"})

    @flask.post("/admin/<admin_id>/test-email")
    def admin_test_email(admin_id):
        """Sends a test email to the address given, and says exactly why it failed if it did."""
        require_admin(admin_id)
        to = str((request.get_json(silent=True) or {}).get("to") or "").strip()
        if "@" not in to or len(to) > 200:
            abort(400, "Enter an email address.")
        kind = str((request.get_json(silent=True) or {}).get("kind") or "")
        if kind in ("soon", "ended", "followup", "left3"):    # the real ad-test reminder, with a sample business name
            subj, text, page = trial_mail.render(kind, "Test business", plan_prices(), f"{billing.fee_percent():g}%", public_base())
            ok, why = mailer.send_checked(to, "[Test] " + subj, text, page)
        elif kind in client_mail.KINDS:             # orders, weekly, live, paused, renews: made-up numbers
            subj, text, page = client_mail.render(kind, "Test business", client_mail.sample(kind), public_base())
            ok, why = mailer.send_checked(to, "[Test] " + subj, text, page)
        else:
            ok, why = mailer.send_checked(to, "ProAds test email", "Hello,\n\nThis is a test email from ProAds. Email sending works.",
                                          '<p style="margin:0 0 12px">Hello,</p><p style="margin:0 0 12px">This is a test email from '
                                          '<b>ProAds</b>. Email sending works.</p>')
        with state.lock:
            sent = [dict(zip(("client_id", "kind", "sent_at"), r)) for r in state.store.db.execute(
                "SELECT client_id, kind, sent_at FROM trial_mails ORDER BY sent_at DESC LIMIT 10")]
        return {"sent": ok, "error": why or None, "from": os.environ.get("SMTP_FROM"), "host": os.environ.get("SMTP_HOST"),
                "port": os.environ.get("SMTP_PORT", "587"), "recent_reminders": sent}

    @flask.post("/admin/<admin_id>/check-link/<client_id>")
    def admin_check_link(admin_id, client_id):
        """A private read-only page of one business's tracking totals (no customer details) for 24 hours, for
        someone who can't sign in. {"cancel": true} stops every check link of that business."""
        require_admin(admin_id)
        if state.clients.get(client_id) is None and not state.accounts.get(client_id):
            abort(404, "unknown account")
        body = request.get_json(silent=True) or {}
        with state.lock:
            if body.get("cancel"):
                return {"cancelled": state.check_links.cancel_all(client_id)}
            token, exp = state.check_links.create(client_id, admin_id, int(body.get("hours") or checklink.HOURS))
        log.info("admin %s made a check link for %s", admin_id, client_id)
        return {"link": f"{public_base()}/check/{token}", "expires_at": exp}

    @flask.get("/check/<token>")
    @flask.get("/tracking-check/<token>")      # same page; some readers saved an older robots.txt that blocked /check/
    def check_page(token):
        with state.lock:
            client_id = state.check_links.resolve(token)
            if not client_id:
                r = Response("<!doctype html><meta name=robots content=noindex><p>This check link has expired or was cancelled. "
                             "Ask the ProAds admin for a new one.</p>", status=404, mimetype="text/html")
                r.headers["Cache-Control"] = "no-store"
                return r
            exp = state.store.db.execute("SELECT MAX(expires_at) FROM check_links WHERE client_id=?", (client_id,)).fetchone()[0]
            cfg = state.config(client_id)
            eng = state.engine(client_id)
            purchases = eng.store.purchases(client_id)
            refunded = {p.external_id: eng.store.refunded_amount(client_id, p.external_id) for p in purchases}
            d = checklink.build(state.store.db, client_id, purchases, lambda p: refunded.get(p.external_id, 0.0),
                                cfg.get("timezone") or "Asia/Dubai")
            db = state.store.db
            shop = db.execute("SELECT connected_at, sync_status, last_sync FROM shopify_shops WHERE client_id=?", (client_id,)).fetchone()
            d["shopify"] = {"app": bool(shop), "app_connected_at": shop[0] if shop else None, "app_sync": shop[1] if shop else None,
                            "app_last_sync": shop[2] if shop else None, "signing_key": bool(cfg.get("shopify_webhook_secret")),
                            **state.check_links.hooks(client_id)}
        page = checklink.render(cfg.get("name") or client_id, cfg.get("currency", "AED"), d, exp, html.escape)
        r = Response(page, mimetype="text/html")
        r.headers["Cache-Control"] = "no-store"
        r.headers["X-Robots-Tag"] = "noindex, nofollow"
        r.headers["Referrer-Policy"] = "no-referrer"
        return r

    @flask.post("/admin/<admin_id>/delete/<client_id>")
    def admin_delete(admin_id, client_id):
        require_admin(admin_id)
        if (request.get_json(silent=True) or {}).get("confirm") != client_id:
            abort(400, "send {\"confirm\": \"<account id>\"} to delete")
        if not state.accounts.get(client_id):
            abort(404, "unknown account")
        with state.lock:
            state.accounts.delete_everything(client_id)
            state.check_links.cancel_all(client_id)
            state.learnings.forget(client_id)
            state.learnings.forget(client_id + ":archived")
            for cache in (state.engines, state.posts, state.trained_at):
                cache.pop(client_id, None)
        log.info("admin %s deleted account %s", admin_id, client_id)
        return {"deleted": True}

    @flask.post("/auth/logout")
    def logout():
        token = request.headers.get("X-API-Key", "")
        if token:
            with state.lock:
                state.accounts.end_session(token)
        return {"ok": True}

    @flask.get("/status/<client_id>")
    def status(client_id):
        """What is connected for this business; also used to check a sign-in."""
        state.require_key(client_id)
        cfg = state.config(client_id)
        meta = cfg.get("meta", {})
        ai = state.ai or MetaAI()
        with state.lock:
            payments = state.store.last_payment_by_source(client_id)
            totals = state.store.totals(client_id)
            posts = len(state.posts_for(client_id))
            codes = len(state.store.promos(client_id))
            shop = state.store.shop_for(client_id)
        shop_info = {"available": shopify_app.available(), "connected": bool(shop)}
        ig_s = state.ads_settings(client_id, is_admin(client_id)) or {}
        if shop:
            shop_info.update({k: shop[k] for k in ("shop", "connected_at", "sync_status", "sync_message",
                                                   "last_sync", "imported")})
            shop_info["all_orders"] = "read_all_orders" in (shop["scope"] or "")
        return {
            "client_id": client_id,
            "name": cfg.get("name", client_id),
            "self_serve": bool(cfg.get("self_serve")),
            "has_password": state.accounts.has_password(client_id) if state.accounts.get(client_id) else True,
            "instagram_ready": bool(ig_s.get("instagram_id")),
            "instagram_why": "" if ig_s.get("instagram_id") or not ig_s else
                             state.instagram_lookup(client_id, ig_s).get("why", ""),
            "admin": is_admin(client_id),
            "viewer": state.accounts.session_viewer(request.headers.get("X-API-Key", "")),
            "currency": cfg.get("currency", "AED"),
            "website": cfg.get("website", ""),
            "connections": {
                "shopify_hooks": {"connected": bool(cfg.get("shopify_webhooks_own")),
                                  "url": f"{public_base()}/webhooks/shopify/{client_id}",
                                  "last": (payments.get("shopify") or {}).get("last"), "orders": (payments.get("shopify") or {}).get("count", 0),
                                  "merged": state.store.db.execute("SELECT COUNT(*) FROM merged_payments WHERE client_id=? AND source='shopify'",
                                                                   (client_id,)).fetchone()[0]},
                "shopify": {"configured": bool(cfg.get("shopify_webhook_secret") or shop),
                            **payments.get("shopify", {})},
                "shopify_app": shop_info,
                "tiktok": state.tiktok.public(client_id),
                "windsor": windsor.WindsorStore.public(state.windsor.get(client_id)),
                "tiktok_ads": tiktok_api.TikTokAdsStore.public(state.tiktok_ads.get(client_id)),
                "stripe": {"configured": bool(cfg.get("stripe_webhook_secret")) or bool(state.stripe_links.get(client_id)),
                           **payments.get("stripe", {})},
                "stripe_api": stripe_sync.StripeLinks.public(state.stripe_links.get(client_id)),
                "uploads": payments.get("csv", {}),
                "meta_capi": {"configured": bool(meta.get("dataset_id") and meta.get("access_token")),
                              "live": bool(meta.get("live"))},
                "meta_pixel": (lambda r: {"connected": True, "pixel_id": r[0], "name": r[1] or ""} if r else {"connected": False})(
                    state.store.db.execute("SELECT pixel_id, name FROM meta_pixel_links WHERE client_id=?", (client_id,)).fetchone()),
                "ai": {"configured": ai.available},
                "ads_publish": {"configured": state.ads_settings(client_id, is_admin(client_id)) is not None},
                "meta_login": {k: v for k, v in meta_connect.public_view(state.meta_conns.get(client_id)).items()
                               if k not in ("ad_accounts", "pages")},
            },
            "totals": totals, "posts": posts, "tracking_codes": codes,
            "webhooks": {"stripe": f"/webhooks/stripe/{client_id}", "shopify": f"/webhooks/shopify/{client_id}"},
        }

    # ---------------- ProAds subscriptions (Stripe Billing) ----------------
    def stripe_api():
        if not billing.available():
            abort(503, "Paid plans aren't switched on yet.")
        return billing.Stripe(state.stripe_http)

    @flask.get("/billing/<client_id>")
    def billing_status(client_id):
        state.require_key(client_id)
        with state.lock:
            b = state.billing.get(client_id) or {}
        out = {"available": billing.available(), "status": b.get("status"), "active": b.get("status") in billing.ACTIVE,
               "period_end": b.get("period_end"), "cancel_at_period_end": bool(b.get("cancel_at_period_end")),
               "has_customer": bool(b.get("customer_id")), "trial_days": billing.settings()["trial_days"],
               "ads": state.billing.ads_access(client_id), "price": None,
               "fee_percent": billing.fee_percent(), "spend_so_far": None}
        if b.get("status") in billing.ACTIVE and b.get("period_start") and billing.fee_percent() > 0:
            try:
                spend, cur = spend_so_far(client_id, int(b["period_start"]))
                out["spend_so_far"] = {"spend": spend, "currency": cur, "estimate": True,
                                       "fee": billing.fee_amount(spend, billing.fee_percent()) / 100, "fee_currency": cur}
            except Exception as e:
                log.info("could not read ad spend for %s: %s", client_id, e)
        with state.lock:
            out["fee_periods"] = [{k: p[k] for k in ("id", "kind", "parent_id", "status", "completeness", "reason",
                                                     "period_start", "period_end", "invoice_id", "invoice_currency")}
                                  | {"fee": (p["fee_minor"] or 0) / 100 if p["fee_minor"] is not None else None,
                                     "spend": (p["detail"] or {}).get("spend_in_invoice_currency")}
                                  for p in state.fees.for_client(client_id)]
        out["settle_hours"] = settlement.SETTLE_HOURS
        with state.lock:
            out["tier"] = "premium" if is_admin(client_id) else state.billing.tier(client_id)
        out["premium_available"] = billing.premium_available()
        out["premium_price"] = None
        if out["available"]:
            try:
                st = billing.Stripe(state.stripe_http)
                out["price"] = billing.price_info(st)
                if out["premium_available"]:
                    out["premium_price"] = billing.price_info(st, billing.premium_price_id(st))
            except billing.BillingError as e:
                log.warning("could not read the Stripe price: %s", e)
        return out

    @flask.get("/billing/<client_id>/fees/<int:period_id>")
    def billing_fee_detail(client_id, period_id):
        """How one fee was worked out: every campaign, ad account, time zone, day, exchange rate and the formula."""
        state.require_key(client_id)
        with state.lock:
            p = state.fees.get(period_id)
        if not p or p["client_id"] != client_id:
            abort(404, "no such fee")
        return {k: p[k] for k in ("id", "kind", "parent_id", "status", "completeness", "reason", "period_start",
                                  "period_end", "invoice_id", "invoice_currency", "detail")} | \
            {"fee": (p["fee_minor"] or 0) / 100, "reference": f"FP-{p['id']}",
             "description": settlement.describe(p) if p["detail"] else None,
             "note": settlement.INCOMPLETE_NOTE if p["completeness"] == "incomplete" else None,
             "final_after": (p["billed_at"] + settlement.RECHECK_AFTER_DAYS * 86400) if p.get("billed_at") else None}

    @flask.post("/billing/<client_id>/checkout")
    def billing_checkout(client_id):
        """Stripe's hosted payment page for the monthly plan. The browser goes there next."""
        state.require_key(client_id)
        stripe = stripe_api()
        tier = "premium" if (request.get_json(silent=True) or {}).get("tier") == "premium" else "pro"
        if tier == "premium" and not billing.premium_available():
            abort(503, "Premium isn't switched on yet.")
        with state.lock:
            b = state.billing.get(client_id) or {}
        if b.get("status") in billing.ACTIVE:
            abort(409, "You already have an active plan. Use the switch button to change it.")
        with state.lock:
            state.funnel.mark(client_id, "checkout", int(time.time()))
        acct = state.accounts.get(client_id) or {}
        try:
            url = billing.checkout_session(stripe, client_id, acct.get("email", ""), b.get("customer_id"),
                                           public_base(), first_time=not b.get("subscription_id"), tier=tier)
        except billing.BillingError as e:
            abort(502, f"Stripe: {e}")
        return {"url": url}

    @flask.post("/billing/<client_id>/switch")
    def billing_switch(client_id):
        """Move an active plan between Pro and Premium (Stripe charges or credits the difference)."""
        state.require_key(client_id)
        stripe = stripe_api()
        tier = (request.get_json(silent=True) or {}).get("tier")
        if tier not in ("pro", "premium"):
            abort(400, "send JSON with 'tier': 'pro' or 'premium'")
        if tier == "premium" and not billing.premium_available():
            abort(503, "Premium isn't switched on yet.")
        with state.lock:
            b = state.billing.get(client_id) or {}
        if b.get("status") not in billing.ACTIVE or not b.get("subscription_id"):
            abort(409, "No active plan yet. Choose a plan first.")
        try:
            billing.change_tier(stripe, b["subscription_id"], tier)
        except billing.BillingError as e:
            abort(502, f"Stripe: {e}")
        with state.lock:
            state.billing.upsert(client_id, tier=tier)
        return {"tier": tier}

    @flask.post("/billing/<client_id>/portal")
    def billing_portal(client_id):
        """Stripe's page to change card, download invoices or cancel."""
        state.require_key(client_id)
        stripe = stripe_api()
        with state.lock:
            b = state.billing.get(client_id) or {}
        if not b.get("customer_id"):
            abort(400, "No billing account yet. Upgrade first.")
        try:
            return {"url": billing.portal_session(stripe, b["customer_id"], public_base() + "/app#/billing")}
        except billing.BillingError as e:
            abort(502, f"Stripe: {e}")

    @flask.post("/webhooks/proads-billing")
    def billing_webhook():
        secret = billing.settings()["webhook_secret"]
        payload = request.get_data()
        if not secret or not stripe_signature_ok(payload, request.headers.get("Stripe-Signature", ""), secret):
            abort(400, "bad signature")
        try:
            event = json.loads(payload)
        except ValueError:
            abort(400, "bad JSON")
        obj0 = (event.get("data") or {}).get("object") or {}
        if event.get("type") == "checkout.session.completed" and obj0.get("mode") == "payment" \
                and (obj0.get("metadata") or {}).get("kind") == "conquest_plan" and obj0.get("payment_status") == "paid":
            ccid = obj0.get("client_reference_id") or (obj0.get("metadata") or {}).get("client_id")
            if ccid and state.known(ccid):
                with state.lock:
                    if state.conquest.credit(ccid, obj0.get("id") or f"s:{time.time_ns()}"):
                        log.info("conquest plan bought by %s", ccid)
        with state.lock:
            cid = state.billing.handle(event, state.known)
        if cid and event.get("type") == "checkout.session.completed":
            with state.lock:
                state.funnel.mark(cid, "plan", int(time.time()))
        if state.billing_sync:
            billing_mails(event, cid)
        else:
            threading.Thread(target=billing_mails, args=(event, cid), daemon=True, name="billing-mail").start()
        if cid:
            log.info("billing %s for %s", event.get("type"), cid)
            if state.billing_sync:
                enforce_ads_trials()
            else:
                threading.Thread(target=enforce_ads_trials, daemon=True, name="ads-access").start()
        obj = (event.get("data") or {}).get("object") or {}
        if event.get("type") == "invoice.created" and obj.get("status") == "draft" \
                and obj.get("billing_reason") == "subscription_cycle":
            if state.billing_sync:
                on_invoice_created(obj)
            else:
                threading.Thread(target=on_invoice_created, args=(obj,), daemon=True, name="spend-fee").start()
        if event.get("type") == "customer.subscription.deleted" and cid:
            # the last, partial period: settled and billed on its own invoice like any other
            start = billing._period_start(obj)
            end = int(obj.get("ended_at") or obj.get("canceled_at") or time.time())
            with state.lock:
                state.fees.open(cid, obj.get("customer") or "", (obj.get("currency") or "").upper(), start, end)
        try:
            if event.get("type") == "invoice.paid":
                record_proads_invoice(obj)
            elif event.get("type") == "charge.refunded":
                record_proads_refund(obj)
            elif event.get("type") == "charge.dispute.closed" and obj.get("status") == "lost":
                record_proads_chargeback(obj)
        except Exception as e:                       # never fail the webhook (Stripe would retry forever)
            log.warning("ProAds revenue record for %s failed: %s", event.get("type"), e)
        return {"received": True}

    # ---------- ProAds' own revenue: paid invoices become ProAds' purchase data ----------
    REV_SOURCE = "proads_billing"

    def proads_admin() -> str:
        return next(iter(sorted(_admins(state))), "pro")

    def record_proads_invoice(inv: dict) -> Optional[dict]:
        """One paid Stripe invoice. First paid subscription invoice = a new customer (sent to Meta as a Purchase,
        with the collected value); renewals and ad-spend fees are revenue only. Idempotent by invoice ID."""
        inv_id = inv.get("id")
        amount_paid = int(inv.get("amount_paid") or 0)
        if not inv_id or amount_paid <= 0 or inv.get("status") not in (None, "paid"):
            return None
        with state.lock:
            sub_details = inv.get("subscription_details") or ((inv.get("parent") or {}).get("subscription_details")) or {}
            cid = state.billing.by_customer(inv.get("customer") or "") or (sub_details.get("metadata") or {}).get("client_id") \
                or (inv.get("metadata") or {}).get("client_id")
            if not cid or is_admin(cid) or not state.known(cid) or state.revenue.get(inv_id):
                return None
            currency = (inv.get("currency") or "").upper()
            net_minor = max(0, amount_paid - proads_revenue.invoice_tax(inv))
            meta = inv.get("metadata") or {}
            if meta.get("kind") == "ad_spend_fee":
                kind = "fee"
            elif meta.get("kind") == "conquest_plan":
                kind = "addon"
            elif inv.get("billing_reason") in ("subscription_create", "subscription_cycle", "subscription_update",
                                               "subscription") or inv.get("subscription") or sub_details.get("subscription"):
                kind = "renewal" if state.revenue.has_first(cid) else "first"
            else:
                kind = "fee"
            acct = state.accounts.get(cid) or {}
            utm = state.accounts.attribution(cid) or {}
            ctx = growth.load_ctx(acct.get("ads_ctx")) or {}
            charge, pi = proads_revenue.invoice_payment_refs(inv)
            paid_at = int(((inv.get("status_transitions") or {}).get("paid_at")) or time.time())
            row = {"invoice_id": inv_id, "client_id": cid, "kind": kind, "tier": state.billing.tier(cid),
                   "amount": round(proads_revenue.major(net_minor, currency), 2),
                   "tax": round(proads_revenue.major(amount_paid - net_minor, currency), 2),
                   "currency": currency, "paid_at": paid_at, "charge_id": charge, "payment_intent": pi, "utm": utm}
            if not state.revenue.add(row):
                return None
            admin = proads_admin()
            fbclid = None
            if ctx.get("fbc") and ctx["fbc"].count(".") >= 3:
                fbclid = ctx["fbc"].split(".", 3)[3]
            p = Payment(client_id=admin, source=REV_SOURCE, external_id=inv_id, kind="purchase", amount=row["amount"],
                        currency=currency, occurred_at=datetime.fromtimestamp(paid_at, timezone.utc),
                        email=acct.get("email"), phone=acct.get("phone"), customer_id=cid, fbclid=fbclid,
                        items=[LineItem(sku=f"proads-{kind}", name=f"ProAds {row['tier'].title()} ({kind})", quantity=1,
                                        unit_price=row["amount"])],
                        utm_source=utm.get("utm_source") or None, utm_medium=utm.get("utm_medium") or None,
                        utm_campaign=utm.get("utm_campaign") or None, utm_content=utm.get("utm_content") or None,
                        client_user_agent=ctx.get("ua"), client_ip_address=ctx.get("ip"),
                        event_source_url=ctx.get("url"), fbp=ctx.get("fbp"), fbc=ctx.get("fbc"))
            state.store.add(p)
            # ProAds' own Pixel gets these directly below; the admin's general pipeline must never send them again
            state.store.mark_sent(admin, REV_SOURCE, inv_id)
        if kind == "first" and ctx:                  # only with the visitor's ads consent, like sign-up events
            ev = growth.build_event("Purchase", acct, ctx, f"proads:first:{inv_id}", value=row["amount"], currency=currency,
                                    custom={"content_name": f"ProAds {row['tier'].title()}", "proads_source": "stripe_first_payment"},
                                    event_time=paid_at if paid_at > time.time() - 6 * 86400 else None)
            state.emit_growth(ev)
            with state.lock:
                state.store.db.execute("UPDATE proads_revenue SET sent_to_meta=1 WHERE invoice_id=?", (inv_id,))
                state.store.db.commit()
        log.info("ProAds revenue: %s %s %s from %s (%s)", kind, row["amount"], currency, cid, inv_id)
        return row

    def _net_share(rec: dict, gross_minor: int, currency: str) -> float:
        """A refund in Stripe includes tax; take out the same tax share the invoice had."""
        gross = proads_revenue.major(gross_minor, currency)
        total = rec["amount"] + rec["tax"]
        return round(gross * (rec["amount"] / total) if total else gross, 2)

    def _record_reversal(rec: dict, ext_id: str, amount: float, why: str) -> None:
        admin = proads_admin()
        acct = state.accounts.get(rec["client_id"]) or {}
        p = Payment(client_id=admin, source=REV_SOURCE, external_id=ext_id, kind="refund", amount=amount,
                    currency=rec["currency"], occurred_at=datetime.now(timezone.utc), email=acct.get("email"),
                    phone=acct.get("phone"), customer_id=rec["client_id"], refund_of=rec["invoice_id"])
        if state.store.add(p):
            state.store.mark_sent(admin, REV_SOURCE, ext_id)
        if rec["kind"] == "first":
            ctx = growth.load_ctx(acct.get("ads_ctx"))
            if ctx:
                state.emit_growth(growth.build_event("Refund", acct, ctx, f"proads:{ext_id}", value=amount,
                                                     currency=rec["currency"], custom={"proads_source": why}))

    def record_proads_refund(charge: dict) -> Optional[dict]:
        """charge.refunded carries the running total refunded: record only the increase, once."""
        inv = charge.get("invoice") if isinstance(charge.get("invoice"), str) else None
        with state.lock:
            rec = state.revenue.find_payment(charge.get("id"), charge.get("payment_intent"), inv)
            if not rec:
                return None
            total = _net_share(rec, int(charge.get("amount_refunded") or 0), rec["currency"])
            total = min(total, rec["amount"])
            delta = round(total - rec["refunded"], 2)
            if delta <= 0:
                return None
            state.revenue.set_refunded(rec["invoice_id"], total)
            _record_reversal(rec, f"refund:{charge.get('id')}:{int(charge.get('amount_refunded') or 0)}", delta, "stripe_refund")
        log.info("ProAds refund %s on %s", delta, rec["invoice_id"])
        return {**rec, "refunded": total}

    def record_proads_chargeback(dispute: dict) -> Optional[dict]:
        with state.lock:
            ext = f"chargeback:{dispute.get('id')}"
            if state.store.db.execute("SELECT 1 FROM payments WHERE source=? AND external_id=?", (REV_SOURCE, ext)).fetchone():
                return None
            rec = state.revenue.find_payment(dispute.get("charge"), dispute.get("payment_intent"), None)
            if not rec:
                return None
            amount = min(_net_share(rec, int(dispute.get("amount") or 0), rec["currency"]),
                         round(rec["amount"] - rec["refunded"] - rec["chargeback"], 2))
            if amount <= 0:
                return None
            state.revenue.add_chargeback(rec["invoice_id"], amount)
            _record_reversal(rec, ext, amount, "stripe_chargeback")
        log.info("ProAds chargeback %s on %s", amount, rec["invoice_id"])
        return rec
    state.record_proads_invoice = record_proads_invoice

    def acquisition_for() -> dict:
        """Customer Acquisition Profit for ProAds itself, per campaign that brought paying subscribers."""
        admin = proads_admin()
        econ_in = None
        with state.lock:
            rows = state.revenue.all()
            launches = state.launches.list(admin)
            econ_in = state.economics.get(admin)
        slug_to = {}
        for l in launches:
            slug_to.setdefault(l.get("utm_slug") or meta_ads._slug(l.get("name", ""), 30), []).append(l)
        spend, names, raw = {}, {}, {}
        today = datetime.now(timezone.utc).date().isoformat()
        rev_cur = (rows[0]["currency"] if rows else "AED") or "AED"
        with state.lock:
            for slug, ls in slug_to.items():
                try:
                    raw[slug] = state.ledger.total([l["campaign_id"] for l in ls], "2000-01-01", "2100-01-01")
                except ValueError:
                    continue
                names[slug] = ls[0].get("name") or slug
        for slug, (amt, cur) in raw.items():         # e.g. THB ad spend vs AED subscriptions: compare in one currency
            try:
                spend[slug] = round(amt * billing.fx_rate(cur or rev_cur, rev_cur), 2)
            except Exception as e:
                log.info("no exchange rate %s->%s for acquisition cost: %s", cur, rev_cur, e)
        env_cost = os.environ.get("PROADS_SERVICE_COST_PER_CLIENT", "").strip()
        service, is_estimate, cost_source = None, True, "not set"
        if env_cost:
            try:
                service = float(env_cost)
                is_estimate = os.environ.get("PROADS_SERVICE_COST_IS_ACTUAL", "") not in ("1", "true", "yes")
                cost_source = "server setting"
            except ValueError:
                pass
        if service is None and econ_in:
            service = round(float(econ_in.get("product_cost", 0)) + float(econ_in.get("other_costs", 0)) +
                            float(econ_in.get("delivery_cost", 0)), 2)
            cost_source = "Profit engine inputs"
        out = proads_revenue.acquisition_profit(rows, spend, names, service, is_estimate)
        out["service_cost_source"] = cost_source
        out["spend_converted_from"] = sorted({c for _, c in raw.values() if c and c != rev_cur})
        out["note"] = ("Acquisition contribution = first payment collected (after tax, discounts, refunds and lost chargebacks) "
                       "- campaign spend per new subscriber - service cost per subscriber. "
                       + ("Service cost is an ESTIMATE until actual costs are set." if is_estimate else "Service cost is actual."))
        return out

    # ---------- Purchase Funnel Optimiser ----------
    META_SOURCES = ("meta", "facebook", "instagram", "fb", "ig")

    def from_meta_ads(u: dict) -> bool:
        return (u.get("utm_medium") or "").lower() == "paid" and (u.get("utm_source") or "").lower() in META_SOURCES

    # ---------------- partner program ----------------
    @flask.post("/t/ref")
    def partner_click():
        """A visit through a partner's link (counted per partner per day; nothing about the visitor)."""
        code = affiliates.clean_code((request.get_json(silent=True) or {}).get("code", ""))
        with state.lock:
            if code:
                state.partners.click(code)
        return ("", 204)

    def partner_report(code: str) -> dict:
        with state.lock:
            rows = state.revenue.all()
            return state.partners.report(code, rows, lambda c: state.billing.active(c))

    @flask.get("/admin/<admin_id>/console/summary")
    def admin_console_summary(admin_id):
        """One read-only summary of ProAds for the EzDevSoft admin console.

        Admin only, reads only ProAds' own data, and knows nothing about any other
        product: the console does the joining. See CONSOLE_CONTRACT.md in proDrop.
        """
        require_admin(admin_id)
        with state.lock:
            rows = state.revenue.all()
            accounts = state.accounts.overview()
            ids = {a["client_id"] for a in accounts} | set(state.clients)
            ids.discard(admin_id)
            paying = {cid: state.billing.active(cid) for cid in ids} if billing.available() else {}
            access = {cid: state.billing.ads_access(cid) for cid in ids}
        return console.summary(rows, accounts, access, paying)

    @flask.get("/admin/<admin_id>/partners")
    def admin_partners(admin_id):
        require_admin(admin_id)
        with state.lock:
            plist = state.partners.list()
        base = public_base()
        return {"partners": [{**partner_report(p["code"]), "email": p["email"], "link": f"{base}/?ref={p['code']}",
                              "dashboard": f"{base}/partner/{p['token']}"} for p in plist]}

    @flask.post("/admin/<admin_id>/partners")
    def admin_partner_save(admin_id):
        require_admin(admin_id)
        b = request.get_json(silent=True) or {}
        try:
            with state.lock:
                p = state.partners.save(b.get("code", ""), b.get("name", ""), b.get("email", ""),
                                        float(b.get("percent") or 20), int(b.get("months") or 12), b.get("active", True) is not False)
        except (TypeError, ValueError) as e:
            abort(400, str(e))
        return {"partner": {"code": p["code"], "link": f"{public_base()}/?ref={p['code']}", "dashboard": f"{public_base()}/partner/{p['token']}"}}

    @flask.post("/admin/<admin_id>/partners/<code>/pay")
    def admin_partner_pay(admin_id, code):
        require_admin(admin_id)
        b = request.get_json(silent=True) or {}
        with state.lock:
            if not state.partners.get(code):
                abort(404, "No such partner")
        try:
            with state.lock:
                state.partners.pay(code, float(b.get("amount") or 0), str(b.get("currency") or "AED"), str(b.get("note") or ""))
        except (TypeError, ValueError) as e:
            abort(400, str(e))
        return partner_report(code)

    @flask.get("/partner/<token>")
    def partner_dashboard(token):
        """The partner's own page (private link): what they brought and earned. No client names."""
        with state.lock:
            p = state.partners.by_token(token)
        if not p:
            abort(404)
        r = partner_report(p["code"])
        e = lambda x: html.escape(str(x))
        money = lambda v: f"{r['currency']} {v:,.2f}"
        rows = "".join(f"<tr><td>{e(m['month'])}</td><td>{money(m['earned'])}</td></tr>" for m in r["by_month"]) or \
            "<tr><td colspan=2>Nothing yet. Commission appears once a client you brought pays.</td></tr>"
        pays = "".join(f"<tr><td>{datetime.fromtimestamp(x['at'], timezone.utc):%d %b %Y}</td><td>{e(x['currency'])} {x['amount']:,.2f}</td>"
                       f"<td>{e(x['note'] or '')}</td></tr>" for x in r["payouts"]) or "<tr><td colspan=3>No payouts yet.</td></tr>"
        link = f"{public_base()}/?ref={p['code']}"
        page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>ProAds partner · {e(p['name'])}</title><link rel="icon" href="/proads-logo.png">
<style>body{{margin:0;font-family:Inter,system-ui,sans-serif;background:#FAFAF7;color:#141414}}main{{max-width:760px;margin:0 auto;padding:28px 16px 48px}}
h1{{font-size:28px;margin:18px 0 4px}}.sub{{color:#5C5C5C}}.k{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:20px 0}}
.k div{{background:#fff;border:1px solid #E3E6DD;border-radius:12px;padding:12px 14px}}.k span{{display:block;color:#5C5C5C;font-size:13px}}.k b{{font-size:22px}}
.box{{background:#fff;border:1px solid #E3E6DD;border-radius:12px;padding:14px;margin:14px 0}}code{{word-break:break-all;background:#F3F7EA;padding:6px 8px;border-radius:8px;display:inline-block}}
table{{width:100%;border-collapse:collapse;font-size:14px}}td,th{{text-align:left;padding:8px 6px;border-bottom:1px solid #EEE}}.brand{{display:flex;gap:8px;align-items:center;font-weight:700;font-size:18px}}</style></head>
<body><main><div class="brand"><img src="/proads-logo.png" width="28" height="28" alt="">ProAds partner</div>
<h1>Hi {e(p['name'])}</h1><p class="sub">You earn {r['percent']:g}% of what each client you bring pays ProAds, for their first {r['months']} months (after refunds).</p>
<div class="box"><b>Your link</b><br><code>{e(link)}</code><p class="sub" style="margin:8px 0 0">Anyone who signs up within 90 days of clicking it counts as yours. Code: <b>{e(p['code'])}</b></p></div>
<div class="k"><div><span>Clicks</span><b>{r['clicks']:,}</b></div><div><span>Sign-ups</span><b>{r['signups']:,}</b></div><div><span>Paying now</span><b>{r['paying']:,}</b></div>
<div><span>Earned</span><b>{money(r['earned'])}</b></div><div><span>Paid to you</span><b>{money(r['paid'])}</b></div><div><span>Owed</span><b>{money(r['owed'])}</b></div></div>
<div class="box"><b>Earned by month</b><table>{rows}</table></div><div class="box"><b>Payouts</b><table>{pays}</table></div>
<p class="sub" style="font-size:13px">Questions? Reply to the email you got this link in. Keep this link private.</p></main></body></html>"""
        resp = html_resp(page, cache=0)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    @flask.post("/t/visit")
    def landing_visit():
        """One landing page load, counted per day and campaign only: no cookies, no IP, nothing about the person."""
        body = request.get_json(silent=True) or {}
        clean = lambda k: re.sub(r"[^a-z0-9_.\-]", "", str(body.get(k) or "").lower())[:80]
        day = datetime.now(timezone.utc).date().isoformat()
        camp, src, med = clean("utm_campaign"), clean("utm_source"), clean("utm_medium")
        with state.lock:
            # anyone can call this: cap the distinct rows per day so junk can't grow the database without limit
            n = state.funnel.db.execute("SELECT COUNT(*) FROM landing_visits WHERE day=?", (day,)).fetchone()[0]
            if n >= 300 and not state.funnel.db.execute(
                    "SELECT 1 FROM landing_visits WHERE day=? AND campaign=? AND source=? AND medium=?", (day, camp, src, med)).fetchone():
                camp, src, med = "(other)", "(other)", "(other)"
            state.funnel.visit(day, camp, src, med)
        return ("", 204)

    def meta_rows(client_id: str, launches: list, since: str, until: str) -> dict:
        """campaign_id -> engines.funnel() counts from Meta for the window (cached 10 minutes)."""
        key = ("funnel-meta", client_id, since, until)
        hit = state.ads_cache.get(key)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
        s = state.ads_settings(client_id, is_admin(client_id))
        if not s or not launches:
            return {}
        pub = meta_ads.Publisher(state.ads_http, s)
        out = {}
        for l in launches:
            try:
                data = pub.insights([l["campaign_id"]], since, until,
                                    fields="spend,impressions,clicks,inline_link_clicks,actions,action_values,account_currency")
            except meta_ads.PublishError as e:
                log.info("funnel insights for %s skipped: %s", l["campaign_id"], e)
                continue
            out[l["campaign_id"]] = engines.funnel(data[0] if data else {})
        state.ads_cache[key] = (time.time(), out)
        return out

    def proads_funnel(period: int, pick: str) -> dict:
        """ProAds' own funnel: Meta clicks -> landing visits -> sign-ups -> active -> checkout -> plan -> first payment.
        Everything after the click follows the people who signed up in the window (a cohort), whenever they went on."""
        admin = proads_admin()
        today = datetime.now(timezone.utc).date()
        with state.lock:
            started = state.funnel.started_at()
            launches = state.launches.list(admin)
            marks = state.funnel.marks()
            firsts = {r["client_id"]: r for r in state.revenue.all() if r["kind"] == "first"}
        start = max(today - timedelta(days=period - 1), datetime.fromtimestamp(started, timezone.utc).date())
        since = start.isoformat()
        days = (today - start).days + 1
        slug_of = {l["campaign_id"]: l.get("utm_slug") or meta_ads._slug(l.get("name", ""), 30) for l in launches}
        names = {}
        for l in launches:
            names.setdefault(slug_of[l["campaign_id"]], l.get("name") or slug_of[l["campaign_id"]])
        meta = meta_rows(admin, launches, since, today.isoformat())
        with state.lock:
            visits = state.funnel.visits(since)
            signed = state.store.db.execute("SELECT client_id, activated_at, attribution FROM accounts WHERE created_at >= ?",
                                            (since,)).fetchall()
        try:
            trial_days = max(0, int(os.environ.get("PROADS_TRIAL_DAYS", "0") or 0))
        except ValueError:
            trial_days = 0
        people = []
        for cid, activated, attr in signed:
            try:
                u = json.loads(attr) if attr else {}
            except ValueError:
                u = {}
            m = marks.get(cid, {})
            with state.lock:
                plan = "plan" in m or (state.billing.get(cid) or {}).get("subscription_id") is not None
            plan_at = m.get("plan")
            people.append({"meta": from_meta_ads(u), "slug": u.get("utm_campaign") or "", "active": bool(activated),
                           "checkout": "checkout" in m or plan, "plan": plan, "paid": cid in firsts,
                           # old enough to have been charged: trial over plus a few days for retries
                           "plan_mature": plan and (plan_at is None or plan_at < time.time() - (trial_days + 3) * 86400)})

        def stages_for(slug: Optional[str]) -> list[dict]:
            ids = [c for c, sl in slug_of.items() if slug is None or sl == slug]
            clicks = sum(meta[c]["link_clicks"] for c in ids if c in meta) if meta else None
            v = sum(n for camp, src, med, n in visits if med == "paid" and src in META_SOURCES and (slug is None or camp == slug))
            ppl = [p for p in people if p["meta"] and (slug is None or p["slug"] == slug)]
            src_meta, src_us, src_stripe = "Meta (link clicks)", "ProAds", "Stripe (money collected)"
            return [{"key": "clicks", "label": "Ad clicks", "count": int(clicks) if clicks is not None else None, "source": src_meta},
                    {"key": "visits", "label": "Landing visits", "count": v, "source": "ProAds landing page (page loads from Meta ads)"},
                    {"key": "signups", "label": "Sign-ups", "count": len(ppl), "source": src_us},
                    {"key": "active", "label": "Active (brought in data)", "count": sum(p["active"] for p in ppl), "source": src_us},
                    {"key": "checkout", "label": "Checkout started", "count": sum(p["checkout"] for p in ppl), "source": src_us},
                    {"key": "plan", "label": "Plan started (card added)", "count": sum(p["plan"] for p in ppl), "source": "Stripe"},
                    {"key": "paid", "label": "First payment collected", "count": sum(p["paid"] for p in ppl), "source": src_stripe,
                     "mature": (sum(p["plan_mature"] for p in ppl), sum(p["paid"] and p["plan_mature"] for p in ppl)),
                     "mature_note": f"judged only on plans started over {trial_days + 3} days ago (free trial plus card retries)"}]

        slugs = sorted({s for s in slug_of.values()})
        per = {s: stages_for(s) for s in slugs}
        chosen = pick if pick in per else "all"
        stages = per[chosen] if chosen != "all" else stages_for(None)
        peers = [[{**x, "campaign": names.get(s, s)} for x in st] for s, st in per.items() if s != chosen] if len(per) > 1 else []
        vals = [r["amount"] for r in firsts.values()]
        cur = (next(iter(firsts.values()))["currency"] if firsts else "AED")
        out = purchase_funnel.analyse(stages, "saas", peers, days, round(sum(vals) / len(vals), 2) if vals else None, cur,
                                      unit="paying subscribers")
        meta_lpv = sum(meta[c]["landing_views"] for c in slug_of if c in meta and (chosen == "all" or slug_of[c] == chosen)) if meta else None
        out.update(campaigns=[{"slug": s, "name": names.get(s, s)} for s in slugs], selected=chosen, counted_since=since,
                   ads_connected=bool(state.ads_settings(admin, True)), meta_landing_views=meta_lpv,
                   cohort_note="Sign-ups and every step after them follow people who signed up in this window, "
                               "even if they paid later. People who signed up recently may still pay.")
        return out

    def shop_funnel(client_id: str, period: int, pick: str) -> dict:
        """A client's funnel from Meta (clicks, page views, cart, checkout) ending in VERIFIED purchases when their sales
        data carries ad tracking; otherwise Meta's reported purchases, labelled as such."""
        today = datetime.now(timezone.utc).date()
        start = today - timedelta(days=period - 1)
        with state.lock:
            launches = [l for l in state.launches.list(client_id) if (l.get("conversion") or "purchase") == "purchase"]
        slug_of = {l["campaign_id"]: l.get("utm_slug") or meta_ads._slug(l.get("name", ""), 30) for l in launches}
        names = {}
        for l in launches:
            names.setdefault(slug_of[l["campaign_id"]], l.get("name") or slug_of[l["campaign_id"]])
        meta = meta_rows(client_id, launches, start.isoformat(), today.isoformat())
        with state.lock:
            eng = state.engine(client_id)
            purchases = list(eng.store.purchases(client_id))
            tracked = any(from_meta_ads({"utm_medium": p.utm_medium, "utm_source": p.utm_source}) for p in purchases)
            verified = [(p.utm_campaign or "", p.amount - min(p.amount, eng.store.refunded_amount(client_id, p.external_id)))
                        for p in purchases if start <= p.occurred_at.date() <= today
                        and from_meta_ads({"utm_medium": p.utm_medium, "utm_source": p.utm_source})]
        verified = [(c, v) for c, v in verified if v > 0]

        def stages_for(slug: Optional[str]) -> list[dict]:
            ids = [c for c, sl in slug_of.items() if slug is None or sl == slug]
            g = lambda k: int(sum(meta[c][k] for c in ids if c in meta)) if meta else None
            if tracked:
                paid, src = sum(1 for c, _ in verified if slug is None or c == slug), "Your sales data (paid, after refunds)"
            else:
                paid, src = g("purchase"), "Meta (reported, not verified)"
            return [{"key": "clicks", "label": "Ad clicks", "count": g("link_clicks"), "source": "Meta"},
                    {"key": "visits", "label": "Landing page views", "count": g("landing_views"), "source": "Meta"},
                    {"key": "cart", "label": "Added to cart", "count": g("add_to_cart"), "source": "Meta"},
                    {"key": "checkout", "label": "Checkout started", "count": g("checkout"), "source": "Meta"},
                    {"key": "paid", "label": "Verified purchases" if tracked else "Purchases (Meta)", "count": paid, "source": src}]
        slugs = sorted(set(slug_of.values()))
        per = {s: stages_for(s) for s in slugs}
        chosen = pick if pick in per else "all"
        stages = per[chosen] if chosen != "all" else stages_for(None)
        peers = [[{**x, "campaign": names.get(s, s)} for x in st] for s, st in per.items() if s != chosen] if len(per) > 1 else []
        vals = [v for _, v in verified]
        out = purchase_funnel.analyse(stages, "shop", peers, period, round(sum(vals) / len(vals), 2) if vals else None,
                                      state.config(client_id).get("currency", "AED"), unit="purchases")
        out.update(campaigns=[{"slug": s, "name": names.get(s, s)} for s in slugs], selected=chosen,
                   counted_since=start.isoformat(), verified=tracked, ads_connected=bool(state.ads_settings(client_id, False)))
        return out

    @flask.get("/funnel/<client_id>")
    def funnel_view(client_id):
        state.require_key(client_id)
        try:
            period = int(request.args.get("period") or 30)
        except ValueError:
            period = 30
        period = period if period in (7, 30, 90) else 30
        pick = (request.args.get("campaign") or "all")[:80]
        return proads_funnel(period, pick) if is_admin(client_id) else shop_funnel(client_id, period, pick)
    state.funnel_for = lambda cid, period=30, pick="all": proads_funnel(period, pick) if is_admin(cid) else shop_funnel(cid, period, pick)

    @flask.get("/acquisition/<client_id>")
    def acquisition_endpoint(client_id):
        state.require_key(client_id)
        if not is_admin(client_id):
            abort(403, "only for the ProAds account")
        return acquisition_for()
    state.acquisition_for = acquisition_for

    def enforce_ads_trials() -> list[str]:
        """Pause live campaigns of clients whose free test ended without a plan; resume them once they pay."""
        changed = []
        if not billing.available():
            return changed
        with state.lock:
            clients = {r[0] for r in state.store.db.execute(
                "SELECT DISTINCT client_id FROM ad_launches WHERE status IN ('ACTIVE','PAUSED_BILLING')").fetchall()}
        for cid in sorted(clients):
            if is_admin(cid) or not state.known(cid):
                continue
            with state.lock:
                allowed = state.billing.ads_access(cid)["allowed"]
                launches = state.launches.list(cid)
            want_from, want_to = ("PAUSED_BILLING", "ACTIVE") if allowed else ("ACTIVE", "PAUSED_BILLING")
            for l in launches:
                if l["status"] != want_from:
                    continue
                try:
                    publisher(cid, gate=False).set_status(l, "ACTIVE" if want_to == "ACTIVE" else "PAUSED")
                except Exception as e:
                    log.warning("could not %s campaign %s of %s: %s", "resume" if allowed else "pause",
                                l["campaign_id"], cid, e)
                    continue
                with state.lock:
                    state.launches.set_status(cid, l["campaign_id"], want_to)
                changed.append(f"{cid}:{l['campaign_id']}:{want_to}")
                notify_campaign(cid, l.get("name") or l["campaign_id"], "Facebook & Instagram", want_to, "" if allowed else "billing")
                log.info("%s campaign %s of %s", "resumed" if allowed else "paused (test ended)", l["campaign_id"], cid)
        return changed
    state.enforce_ads_trials = enforce_ads_trials

    def sync_spend(client_id: str, force: bool = False) -> Optional[dict]:
        """Copy new daily spend of every ProAds campaign (however it was switched on) into the ledger."""
        with state.lock:
            launches = state.launches.list(client_id)
        s = state.ads_settings(client_id, is_admin(client_id))
        if not launches or not s:
            return None
        out = ledger.sync(meta_ads.Publisher(state.ads_http, s), state.ledger, client_id, launches,
                          s.get("ad_account", ""), force=force, error_cls=Exception)
        if out["failed"]:
            log.warning("spend sync for %s: %d campaign(s) failed", client_id, len(out["failed"]))
        return out

    def sync_all_spend() -> None:
        with state.lock:
            clients = state.launches.clients()
        for cid in clients:
            try:
                sync_spend(cid)
            except Exception as e:
                log.warning("spend sync for %s failed: %s", cid, e)
    state.sync_all_spend = sync_all_spend

    def spend_so_far(client_id: str, start: int) -> tuple[float, str]:
        """Estimate for the running period (not billed from this; billing settles after the period ends)."""
        with state.lock:
            ids = [l["campaign_id"] for l in state.launches.list(client_id)]
            if not ids:
                return 0.0, ""
            return state.ledger.total(ids, ledger.day(start), ledger.day(int(time.time())))

    def default_payment_method(stripe, client_id: str) -> Optional[str]:
        """The card on their subscription (Checkout saves it there, not on the customer), even if it was cancelled."""
        with state.lock:
            sub = (state.billing.get(client_id) or {}).get("subscription_id")
        if not sub:
            return None
        try:
            return (stripe.get(f"subscriptions/{sub}") or {}).get("default_payment_method")
        except Exception as e:
            log.info("no card on subscription %s: %s", sub, e)
            return None

    def settle_due_periods() -> None:
        """Periods that ended SETTLE_HOURS ago: read the spend once more, then settle and lock them."""
        with state.lock:
            due = state.fees.due()
        for p in due:
            cid = p["client_id"]
            try:
                sync_spend(cid, force=True)
            except Exception as e:
                log.warning("spend sync before settling %s failed: %s", cid, e)
            with state.lock:
                launches = state.launches.list(cid)
                campaigns = [{**l, "created_ts": state.launches.created_ts(l["campaign_id"])} for l in launches]
                connected = state.ads_settings(cid, is_admin(cid)) is not None
            try:
                res = settlement.calculate(p, campaigns, state.ledger, billing.fee_percent(), billing.fx_rate, connected)
            except Exception as e:
                log.warning("settling FP-%s failed, will retry: %s", p["id"], e)
                continue
            with state.lock:
                if res["status"] == "pending":
                    state.fees.set_pending(p["id"], res["reason"])
                else:
                    state.fees.settle(p["id"], res["fee_minor"], res["completeness"], res["detail"])
                    log.info("settled FP-%s for %s: %s %s (%s)", p["id"], cid, res["fee_minor"] / 100,
                             p["invoice_currency"], res["completeness"])
    state.settle_due_periods = settle_due_periods

    def bill_period(stripe, p: dict, invoice_id: Optional[str]) -> Optional[dict]:
        """Put one settled period (or adjustment) on an invoice. Safe to repeat: Stripe is checked for the reference first."""
        ref = f"proads-fee-period-{p['id']}"
        item = billing.existing_item(stripe, p["customer"], ref)
        if not item:
            data = {"customer": p["customer"], "amount": str(p["fee_minor"]), "currency": p["invoice_currency"].lower(),
                    "description": settlement.describe(p), "metadata[kind]": "ad_spend_fee",
                    "metadata[proads_ref]": ref, "metadata[fee_period]": str(p["id"])}
            if invoice_id:
                data["invoice"] = invoice_id
            item = stripe.post("invoiceitems", data, idempotency_key=ref) or {}
        return item

    def on_invoice_created(inv: dict) -> None:
        """A renewal: the period that just ended starts settling. Its fee is billed on its own invoice once settled
        (the renewal invoice is created before the period can settle, so the fee never waits a whole extra month)."""
        with state.lock:
            cid = state.billing.by_customer(inv.get("customer") or "")
        if not cid or billing.fee_percent() <= 0 or inv.get("billing_reason") != "subscription_cycle":
            return
        with state.lock:
            state.fees.open(cid, inv["customer"], inv.get("currency") or "", inv.get("period_start"), inv.get("period_end"))

    def bill_settled_fees() -> None:
        """Every settled fee (and correction) goes out right away on one invoice per customer and currency.
        Crash-safe: each item carries a reference that is looked up in Stripe before anything is created,
        and an item already on an invoice is never invoiced again."""
        with state.lock:
            ready = state.fees.ready()
        groups: dict = {}
        for p in ready:
            groups.setdefault((p["customer"], p["invoice_currency"]), []).append(p)
        for (customer, currency), periods in groups.items():
            stripe = billing.Stripe(state.stripe_http)
            try:
                made = [(p, bill_period(stripe, p, None)) for p in periods]
                loose = [p for p, item in made if not item.get("invoice")]
                invoice_id = None
                if loose:
                    ids = "-".join(str(p["id"]) for p in sorted(loose, key=lambda x: x["id"]))
                    data = {"customer": customer, "auto_advance": "true", "collection_method": "charge_automatically",
                            "pending_invoice_items_behavior": "include", "currency": currency.lower(),
                            "description": "ProAds ad spend fee. Each line shows its FP reference; see Plan & billing for the breakdown.",
                            "metadata[kind]": "ad_spend_fee", "metadata[fee_periods]": ids}
                    pm = default_payment_method(stripe, periods[0]["client_id"])
                    if pm:
                        data["default_payment_method"] = pm
                    invoice_id = (stripe.post("invoices", data, idempotency_key=f"proads-fee-invoice-{ids}") or {}).get("id")
            except Exception as e:
                log.warning("fee invoice for %s failed, will retry: %s", customer, e)
                continue
            with state.lock:
                for p, item in made:
                    state.fees.billed(p["id"], item.get("invoice") or invoice_id, item.get("id"))
            log.info("billed %s for %s", [f"FP-{p['id']}" for p in periods], customer)
    state.bill_settled_fees = bill_settled_fees

    def recheck_billed_fees() -> None:
        """A week after billing, compare with Meta's latest numbers once; bill or credit a material difference separately."""
        with state.lock:
            todo = state.fees.to_recheck()
        for p in todo:
            cid = p["client_id"]
            try:
                sync_spend(cid, force=True)
            except Exception:
                pass
            with state.lock:
                campaigns = [{**l, "created_ts": state.launches.created_ts(l["campaign_id"])} for l in state.launches.list(cid)]
                connected = state.ads_settings(cid, is_admin(cid)) is not None
            if not connected:
                with state.lock:
                    state.fees.mark_rechecked(p["id"])
                continue
            # same exchange rates as when it was settled, so only Meta's spend changes count
            rates = {(f["from"], f["to"]): f["rate"] for f in (p["detail"] or {}).get("fx", [])}
            try:
                res = settlement.calculate(p, campaigns, state.ledger, billing.fee_percent(),
                                           lambda a, b: rates.get((a, b)) or billing.fx_rate(a, b), connected)
            except Exception as e:
                log.info("recheck of FP-%s skipped: %s", p["id"], e)
                continue
            if res["status"] != "settled":
                continue
            diff = res["fee_minor"] - (p["fee_minor"] or 0)
            with state.lock:
                if abs(diff) >= settlement.correction_threshold(p["fee_minor"] or 0):
                    state.fees.adjustment(p, diff, {**res["detail"], "previous_fee": (p["fee_minor"] or 0) / 100,
                                                    "correction": diff / 100})
                    log.info("FP-%s corrected by %s %s", p["id"], diff / 100, p["invoice_currency"])
                else:
                    state.fees.mark_rechecked(p["id"])
    state.recheck_billed_fees = recheck_billed_fees

    # ---------------- Purchase Event Reliability ----------------
    def retry_meta_events() -> None:
        """Re-send ProAds' own events that didn't reach Meta (same event_id, so Meta never counts one twice)."""
        with state.lock:
            due = state.delivery.due()
        for eid, ev in due:
            res = growth.send(ev, state.growth_http)
            with state.lock:
                status = state.delivery.result(eid, res)
            if state.growth_sent is not None:
                state.growth_sent.append((ev, res))
            log.info("retried Meta event %s: %s", eid, status)
        delivery_alert()
    state.retry_meta_events = retry_meta_events

    def delivery_alert(now: Optional[int] = None) -> Optional[str]:
        """Email once a day while ProAds' own events are failing for over 30 minutes."""
        now = int(now or time.time())
        with state.lock:
            h = state.delivery.health("proads", 7, now)
            oldest = state.store.db.execute("SELECT MIN(created_at) FROM meta_delivery WHERE client_id='proads'"
                                            " AND status IN ('retrying','sending','rejected','expired') AND created_at>=?",
                                            (now - 7 * 86400,)).fetchone()[0]
            last = state.store.db.execute("SELECT value FROM funnel_meta WHERE key='delivery_alert_at'").fetchone()
        if h["healthy"] or not oldest or now - oldest < 1800 or (last and now - int(last[0]) < 86400):
            return None
        to = os.environ.get("PROADS_ALERT_EMAIL") or os.environ.get("PROADS_CONTACT_EMAIL")
        text = ("ProAds' events are not reaching Meta.\n\n" + "\n".join(
            f"- {a['text']}" + (f"\n  Fix: {a['fix']}" if a.get("fix") else "") for a in h["alerts"]) +
            "\n\nDetails: Meta learning page in ProAds.")
        if to and mailer.available():
            threading.Thread(target=mailer.send, daemon=True, args=(to, "ProAds: events not reaching Meta", text)).start()
        log.warning("event delivery alert: %s", text.replace("\n", " "))
        with state.lock:
            state.store.db.execute("INSERT INTO funnel_meta (key, value) VALUES ('delivery_alert_at', ?)"
                                   " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(now),))
            state.store.db.commit()
        return text
    state.delivery_alert = delivery_alert

    def proads_delivery() -> dict:
        """ProAds' own events: health, plus every eligible sign-up and first payment checked against Meta's answer."""
        with state.lock:
            h = state.delivery.health("proads", 7)
            since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
            signups = state.store.db.execute("SELECT client_id, ads_ctx FROM accounts WHERE created_at>=?", (since,)).fetchall()
            firsts = [r for r in state.revenue.all() if r["kind"] == "first" and r["paid_at"] >= time.time() - 7 * 86400]
            started = state.store.db.execute("SELECT MIN(created_at) FROM meta_delivery").fetchone()[0]

            def check(event_id: str) -> str:
                d = state.delivery.status_of(event_id)
                if d:
                    return d["status"]
                return "untracked" if not started else "missing"
            rows = []
            for cid, ctx in signups:
                if is_admin(cid):
                    continue
                rows.append({"event": "CompleteRegistration", "who": cid,
                             "status": check(f"signup:{cid}") if ctx else "no_consent"})
            for r in firsts:
                acct = state.accounts.get(r["client_id"]) or {}
                rows.append({"event": "Purchase", "who": r["client_id"], "value": r["amount"], "currency": r["currency"],
                             "status": check(f"proads:first:{r['invoice_id']}") if acct.get("ads_ctx") else "no_consent"})
        eligible = [x for x in rows if x["status"] != "no_consent"]
        tally = {k: sum(1 for x in eligible if x["status"] == k) for k in ("accepted", "retrying", "sending", "rejected", "expired", "missing", "untracked")}
        return {"health": h, "reconciliation": {"eligible": len(eligible), "no_consent": len(rows) - len(eligible), **tally,
                                                "rows": rows[-50:]},
                "configured": bool(os.environ.get("PROADS_META_DATASET_ID") and os.environ.get("PROADS_META_TOKEN")),
                "dataset": os.environ.get("PROADS_META_DATASET_ID") or None,
                "test_mode": bool(os.environ.get("PROADS_META_TEST_CODE")),
                "note": "Eligible = the person accepted ad cookies. 'Missing' means ProAds never tried to send it; "
                        "'untracked' means it happened before delivery tracking started."}

    def client_delivery(client_id: str) -> dict:
        """A client's purchase events: what reached Meta, what's stuck, and why."""
        cfg = state.config(client_id)
        meta = cfg.get("meta", {})
        with state.lock:
            sig = state.signals.summary(client_id)
            stuck = [p for p in state.engine(client_id).store.unsent(client_id)
                     if p.occurred_at.timestamp() < time.time() - 2 * 3600 and p.occurred_at.timestamp() > time.time() - 7 * 86400]
            conn = state.meta_conns.get(client_id)
        alerts = []
        if conn and not meta_connect.public_view(conn)["ready"]:
            alerts.append({"level": "bad", "text": "Your Facebook connection has expired or was signed out by Facebook, so no "
                           "sales are reaching Meta.", "fix": "Reconnect Facebook in Connect."})
        if meta.get("live") and stuck:
            alerts.append({"level": "bad", "text": f"{len(stuck)} paid order{'s' if len(stuck) != 1 else ''} older than 2 hours "
                           "haven't been sent to Meta yet.", "fix": (sig.get("last_error") or {}).get("message")})
        err = sig.get("last_error")
        if err and (not sig.get("last_accepted_at") or err["at"] > sig["last_accepted_at"]):
            alerts.append({"level": "bad", "text": "Meta refused the last delivery of your sales.", "fix": err["message"]})
        if not meta.get("live"):
            alerts.append({"level": "info", "text": "Sales are not being sent to Meta yet (practice mode or no Pixel chosen).",
                           "fix": "Choose your Pixel and switch sending on in Meta learning."})
        return {"signals": sig, "stuck": len(stuck), "alerts": alerts, "healthy": not [a for a in alerts if a["level"] == "bad"]}

    @flask.get("/delivery/<client_id>")
    def delivery_view(client_id):
        state.require_key(client_id)
        return proads_delivery() if is_admin(client_id) else client_delivery(client_id)
    state.proads_delivery = proads_delivery

    # ---------------- Budget Intelligence: human-approved scaling ----------------
    def read_budget(pub, campaign_id: str, currency: str) -> dict:
        """The campaign's daily budget (campaign-level or summed over running ad sets) and Meta's learning status."""
        d = pub._get(campaign_id, "status,effective_status,daily_budget,lifetime_budget,"
                     "adsets.limit(50){id,name,daily_budget,lifetime_budget,effective_status,learning_stage_info}",
                     f"reading the budget of campaign {campaign_id}")
        off = scaling.offset(currency)
        num = lambda v: float(v) / off if v not in (None, "", "0") else 0.0
        sets = [a for a in ((d.get("adsets") or {}).get("data") or []) if a.get("effective_status") == "ACTIVE"]
        lifetime = num(d.get("lifetime_budget")) > 0 or any(num(a.get("lifetime_budget")) > 0 for a in sets)
        adsets = [{"id": a["id"], "name": a.get("name", ""), "daily": num(a.get("daily_budget"))} for a in sets]
        if num(d.get("daily_budget")):
            budget = {"level": "campaign", "daily": num(d.get("daily_budget"))}
        else:
            budget = {"level": "adset", "daily": round(sum(a["daily"] for a in adsets), 2)}
        budget.update(campaign_id=campaign_id, adsets=adsets, lifetime=lifetime)
        learning = [((a.get("learning_stage_info") or {}).get("status") or "").upper() for a in sets]
        return {"status": (d.get("effective_status") or d.get("status") or "").upper(), "budget": budget, "learning": learning}

    def verified_sales(client_id: str, slug: str, since: datetime, settle_days: int) -> dict:
        """Verified paid sales that came from this campaign's own ad links, after refunds.
        settled = old enough for refunds to have arrived; recent = not yet; refund_rate from this business's history."""
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=settle_days)
        meta_link = lambda src, med: (med or "").lower() == "paid" and (src or "").lower() in META_SOURCES
        if is_admin(client_id):
            with state.lock:
                rows = [r for r in state.revenue.all() if r["kind"] == "first"]
            tracked = any(meta_link(r["utm"].get("utm_source"), r["utm"].get("utm_medium")) for r in rows)
            mine = [r for r in rows if r["utm"].get("utm_campaign") == slug and meta_link(r["utm"].get("utm_source"), r["utm"].get("utm_medium"))]
            kept = lambda r: r["amount"] - r["refunded"] - r["chargeback"] > 0.01
            when = lambda r: datetime.fromtimestamp(r["paid_at"], timezone.utc)
            old = [r for r in rows if when(r) < cutoff and when(r) > now - timedelta(days=180)]
            rate = (sum(1 for r in old if not kept(r)) / len(old)) if len(old) >= 10 else 0.0
            inwin = [r for r in mine if when(r) >= since and kept(r)]
            return {"tracked": tracked, "settled": sum(1 for r in inwin if when(r) < cutoff),
                    "recent": sum(1 for r in inwin if when(r) >= cutoff), "refund_rate": rate}
        with state.lock:
            eng = state.engine(client_id)
            ps = list(eng.store.purchases(client_id))
            refunded = {p.external_id: eng.store.refunded_amount(client_id, p.external_id) for p in ps}
        tracked = any(meta_link(p.utm_source, p.utm_medium) for p in ps)
        kept = lambda p: refunded.get(p.external_id, 0) < p.amount
        old = [p for p in ps if cutoff > p.occurred_at > now - timedelta(days=180)]
        rate = (sum(1 for p in old if not kept(p)) / len(old)) if len(old) >= 10 else 0.0
        inwin = [p for p in ps if p.occurred_at >= since and p.utm_campaign == slug and meta_link(p.utm_source, p.utm_medium) and kept(p)]
        return {"tracked": tracked, "settled": sum(1 for p in inwin if p.occurred_at < cutoff),
                "recent": sum(1 for p in inwin if p.occurred_at >= cutoff), "refund_rate": rate}

    def spend_in(client_id: str, campaign_id: str, since_day: str, to_cur: str) -> float:
        with state.lock:
            # no upper cut-off: ledger days are the ad account's local dates, which can be ahead of UTC
            amt, cur = state.ledger.total([campaign_id], since_day, "2100-01-01")
        if cur and to_cur and cur.upper() != to_cur.upper():
            amt *= billing.fx_rate(cur, to_cur)
        return amt

    def scaling_for(client_id: str, only: Optional[str] = None) -> dict:
        admin = is_admin(client_id)
        econ = economics_for(client_id)
        if econ:                                     # sales here are already net of real refunds: don't count them twice
            econ = engines.economics({**econ["inputs"], "refund_rate": 0})
        econ_cur = state.config(client_id).get("currency", "AED").upper()
        with state.lock:
            launches = [l for l in state.launches.list(client_id) if l.get("status") != "DELETED"]
            cap = state.scaling.cap(client_id)
        out = {"cap": cap, "economics": bool(econ), "recommendations": [], "currency": None}
        s = state.ads_settings(client_id, admin)
        if not launches:
            return out
        if s is None:
            return {**out, "error": "Connect Facebook & Instagram again so ProAds can read your budgets."}
        pub = meta_ads.Publisher(state.ads_http, s)
        settle = refund_delay_days(client_id) if not admin else 14
        since = datetime.now(timezone.utc) - timedelta(days=scaling.WINDOW_DAYS)
        reads = {}
        for l in launches:
            with state.lock:
                _, cur = state.ledger.total([l["campaign_id"]], "2000-01-01", "2100-01-01")
            currency = (cur or ads_currency(client_id)).upper()
            try:
                reads[l["campaign_id"]] = (l, currency, read_budget(pub, l["campaign_id"], currency))
            except meta_ads.PublishError as e:
                out["recommendations"].append({"campaign_id": l["campaign_id"], "name": l.get("name", ""), "action": "hold",
                                               "reasons": [str(e)[:200]], "blockers": [], "rec_id": None})
        total_now = sum(r["budget"]["daily"] for _, _, r in reads.values() if r["status"] == "ACTIVE" and not r["budget"]["lifetime"])
        for cid_, (l, currency, r) in reads.items():
            if only and cid_ != only:
                continue
            slug = l.get("utm_slug") or meta_ads._slug(l.get("name", ""), 30)
            sales = verified_sales(client_id, slug, since, settle)
            try:
                spend = spend_in(client_id, cid_, since.date().isoformat(), econ_cur)
            except Exception as e:
                out["recommendations"].append({"campaign_id": cid_, "name": l.get("name", ""), "action": "hold",
                                               "reasons": [f"No exchange rate for {currency} to {econ_cur}: {e}"], "blockers": [], "rec_id": None})
                continue
            with state.lock:
                last = state.scaling.last(client_id, cid_)
            after = None
            if last and last["action"] == "scale_up" and not last["undone_by"]:
                start = datetime.fromtimestamp(last["at"], timezone.utc)
                a_sales = verified_sales(client_id, slug, start, settle)
                after = {"spend": spend_in(client_id, cid_, start.date().isoformat(), econ_cur),
                         "sales": a_sales["settled"] + a_sales["recent"] * (1 - a_sales["refund_rate"])}
            c = {"campaign_id": cid_, "name": l.get("name", ""), "status": r["status"], "budget": r["budget"],
                 "learning": r["learning"], "spend": spend, "sales_settled": sales["settled"], "sales_recent": sales["recent"],
                 "refund_rate": sales["refund_rate"], "tracked": sales["tracked"], "currency": currency, "after_change": after}
            rec = scaling.recommend(c, econ, cap, total_now, last if last and not last["undone_by"] else None)
            rec["learning"] = r["learning"]
            rec["budget_level"] = r["budget"]["level"]
            out["recommendations"].append(rec)
            out["currency"] = out["currency"] or currency
        out["total_daily"] = round(total_now, 2)
        out["spend_currency"] = econ_cur
        return out

    @flask.get("/scaling/<client_id>")
    def scaling_view(client_id):
        state.require_key(client_id)
        out = scaling_for(client_id)
        with state.lock:
            out["history"] = state.scaling.history(client_id)
        return out

    @flask.post("/scaling/<client_id>/settings")
    def scaling_settings(client_id):
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        v = body.get("max_daily")
        try:
            v = None if v in (None, "") else float(v)
        except (TypeError, ValueError):
            abort(400, "Enter the maximum as a number.")
        if v is not None and (v <= 0 or v > 1e7):
            abort(400, "Enter a maximum above zero.")
        with state.lock:
            state.scaling.set_cap(client_id, v)
        return {"ok": True, "max_daily": v}

    def apply_budget(client_id: str, pub, budget: dict, new_daily: float, currency: str) -> tuple[dict, bool]:
        """Write the new daily budget(s) to Meta, then read them back to confirm."""
        targets = scaling.split_budget(budget, new_daily, currency)
        for obj, minor in targets:
            pub._post(obj, {"daily_budget": minor}, f"changing the daily budget of {obj}")
        check = read_budget(pub, budget["campaign_id"], currency)["budget"]
        ok = abs(check["daily"] - new_daily) <= max(0.02 * new_daily, 1.0)
        return {"targets": targets, "read_back": check["daily"]}, ok

    @flask.post("/scaling/<client_id>/apply")
    def scaling_apply(client_id):
        """Carry out ONE recommendation the owner approved. It's re-checked first; if it changed, nothing happens."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        if body.get("confirm") is not True:
            abort(400, "Confirm the change first.")
        camp = str(body.get("campaign_id") or "")
        fresh = scaling_for(client_id, only=camp)
        rec = next((r for r in fresh["recommendations"] if r["campaign_id"] == camp), None)
        if not rec:
            abort(404, "That campaign isn't one ProAds manages.")
        if rec.get("rec_id") != body.get("rec_id") or rec["action"] == "hold":
            resp = jsonify({"error": "The numbers changed since you looked, so the recommendation changed. Review the new one.",
                            "recommendation": rec})
            resp.status_code = 409
            return resp
        s = state.ads_settings(client_id, is_admin(client_id))
        pub = meta_ads.Publisher(state.ads_http, s)
        currency = rec["currency"]
        before = read_budget(pub, camp, currency)
        try:
            if rec["action"] == "pause":
                pub._post(camp, {"status": "PAUSED"}, f"pausing campaign {camp}")
                ok = pub.status_of(camp) == "PAUSED"
                if ok:
                    with state.lock:
                        state.launches.set_status(client_id, camp, "PAUSED")
                detail = {"status": "PAUSED"}
            else:
                detail, ok = apply_budget(client_id, pub, before["budget"], rec["new_daily"], currency)
        except meta_ads.PublishError as e:
            abort(502, str(e))
        with state.lock:
            last = state.scaling.last(client_id, camp)
            change = state.scaling.record(client_id, camp, rec["action"], before["budget"], detail, before["budget"]["daily"],
                                          rec.get("new_daily"), "admin" if is_admin(client_id) else (state.accounts.get(client_id) or {}).get("email"),
                                          rec["reasons"], ok, undoes=last["id"] if rec["action"] == "undo" and last else None)
        state.ads_cache.pop(("engines", client_id), None)
        log.info("budget change %s for %s/%s: %s -> %s (verified %s)", rec["action"], client_id, camp,
                 before["budget"]["daily"], rec.get("new_daily"), ok)
        return {"ok": ok, "change_id": change, "action": rec["action"],
                "message": None if ok else "Meta accepted the request but the budget it reports back differs. Check Ads Manager."}

    @flask.post("/scaling/<client_id>/undo/<int:change_id>")
    def scaling_undo(client_id, change_id):
        """Put back the budgets from before a change ProAds made (within 14 days, if nothing changed since)."""
        state.require_key(client_id)
        if (request.get_json(silent=True) or {}).get("confirm") is not True:
            abort(400, "Confirm the change first.")
        with state.lock:
            hist = {h["id"]: h for h in state.scaling.history(client_id, 200)}
            ch = hist.get(change_id)
            last = state.scaling.last(client_id, ch["campaign_id"]) if ch else None
        if not ch or ch["undone_by"] or ch["action"] == "undo":
            abort(404, "Nothing to undo.")
        if not last or last["id"] != change_id:
            abort(409, "A newer change was made to this campaign since. Undo that one first.")
        if time.time() - ch["at"] > 14 * 86400:
            abort(409, "Too long ago to undo safely. Set the budget you want in Ads Manager.")
        s = state.ads_settings(client_id, is_admin(client_id))
        pub = meta_ads.Publisher(state.ads_http, s)
        before = last["before"]
        with state.lock:
            _, cur = state.ledger.total([ch["campaign_id"]], "2000-01-01", "2100-01-01")
        currency = (cur or ads_currency(client_id)).upper()
        now_b = read_budget(pub, ch["campaign_id"], currency)
        try:
            if ch["action"] == "pause":
                pub._post(ch["campaign_id"], {"status": "ACTIVE"}, f"switching campaign {ch['campaign_id']} back on")
                ok = pub.status_of(ch["campaign_id"]) == "ACTIVE"
                if ok:
                    with state.lock:
                        state.launches.set_status(client_id, ch["campaign_id"], "ACTIVE")
                detail = {"status": "ACTIVE"}
            else:
                off = scaling.offset(currency)
                targets = [(before["campaign_id"], int(round(before["daily"] * off)))] if before["level"] == "campaign" else \
                    [(a["id"], int(round(a["daily"] * off))) for a in before["adsets"] if a.get("daily")]
                for obj, minor in targets:
                    pub._post(obj, {"daily_budget": minor}, f"restoring the daily budget of {obj}")
                back = read_budget(pub, ch["campaign_id"], currency)["budget"]["daily"]
                ok = abs(back - before["daily"]) <= max(0.02 * before["daily"], 1.0)
                detail = {"targets": targets, "read_back": back}
        except meta_ads.PublishError as e:
            abort(502, str(e))
        with state.lock:
            cid2 = state.scaling.record(client_id, ch["campaign_id"], "undo", now_b["budget"], detail, now_b["budget"]["daily"],
                                        before.get("daily"), "admin" if is_admin(client_id) else (state.accounts.get(client_id) or {}).get("email"),
                                        [f"Undo of change #{change_id}"], ok, undoes=change_id)
        state.ads_cache.pop(("engines", client_id), None)
        return {"ok": ok, "change_id": cid2}

    # ---------------- Facebook & Instagram connection (each client's own) ----------------
    def meta_back(result, message=""):
        q = urlencode({"meta": result, **({"message": message} if message else {})})
        return redirect("/app#/upload?" + q)

    OAUTH_COOKIE = "proads_oauth"

    def bound(body: dict, nonce: str):
        """The connect link only works in the browser that asked for it: otherwise someone could send an owner
        their own ProAds connect link and get the owner's Facebook or Shopify attached to the sender's account."""
        resp = jsonify(body)
        secure = request.is_secure or request.headers.get("X-Forwarded-Proto", "") == "https"
        resp.set_cookie(OAUTH_COOKIE, nonce, max_age=1800, httponly=True, secure=secure, samesite="Lax", path="/")
        return resp

    def same_browser(state_arg: str) -> bool:
        got = request.cookies.get(OAUTH_COOKIE, "")
        return bool(got and state_arg and hmac.compare_digest(got, state_arg))

    @flask.post("/connect/<client_id>/meta-pixel")
    def meta_pixel_connect(client_id):
        """Send sales to a Meta Pixel without Facebook Login: its ID plus a Conversions API access token from Events Manager
        (Pixel > Settings > Conversions API > Generate access token). Checked with Meta before it's saved; kept encrypted."""
        state.require_key(client_id)
        b = request.get_json(silent=True) or {}
        pid = re.sub(r"\D", "", str(b.get("pixel_id") or ""))
        tok = re.sub(r"\s+", "", str(b.get("token") or ""))
        if not 10 <= len(pid) <= 20:
            abort(400, "Paste the Pixel ID: the number under the Pixel's name in Events Manager (15-16 digits).")
        if len(tok) < 50 or not tok.startswith("EA"):
            abort(400, "Paste the access token from Events Manager: Pixel > Settings > Conversions API > Generate access token. It starts with EAA.")
        version = meta_connect.settings()["version"]
        http = state.meta_http
        if http is None:
            import requests as http
        try:
            r = http.get(f"https://graph.facebook.com/{version}/{pid}", params={"fields": "id,name", "access_token": tok}, timeout=20)
            body = r.json()
        except Exception as e:
            abort(502, f"Couldn't reach Meta to check the token ({type(e).__name__}). Try again in a minute.")
        if r.status_code != 200 or "error" in body:
            err = body.get("error") or {}
            if err.get("code") == 190:                   # the token itself is wrong or expired
                abort(400, "Meta says this access token isn't valid. Generate a new one in Events Manager and paste it again.")
            # Conversions API tokens may only SEND events, not read the Pixel: prove the pair with one test event
            # (test events show in Events Manager > Test events only; Meta never uses them for reports or ads)
            try:
                tr = http.post(f"https://graph.facebook.com/{version}/{pid}/events", timeout=20, data={
                    "access_token": tok, "test_event_code": "PROADSCHECK",
                    "data": json.dumps([{"event_name": "PageView", "event_time": int(time.time()), "action_source": "website",
                                         "event_source_url": public_base(), "user_data": {"client_ip_address": "127.0.0.1",
                                                                                          "client_user_agent": "ProAds connection check"}}])})
                tb = tr.json()
            except Exception as e:
                abort(502, f"Couldn't reach Meta to check the token ({type(e).__name__}). Try again in a minute.")
            if tr.status_code != 200 or not tb.get("events_received"):
                e2 = tb.get("error") or {}
                msg = e2.get("error_user_msg") or e2.get("message") or err.get("message") or "Meta refused it"
                abort(400, "Meta didn't accept this Pixel ID and token: " + redact(msg)[:200] +
                      ". Check that the token was generated on this same Pixel (Settings > Conversions API).")
            body = {"name": ""}
        with state.lock:
            state.store.db.execute("INSERT INTO meta_pixel_links VALUES (?,?,?,?,?) ON CONFLICT(client_id) DO UPDATE SET pixel_id=excluded.pixel_id,"
                                   " name=excluded.name, token_enc=excluded.token_enc, added_at=excluded.added_at",
                                   (client_id, pid, str(body.get("name") or "")[:80], shopify_app.encrypt(tok), int(time.time())))
            state.store.db.commit()
        state.nudge_meta(client_id)
        return {"connected": True, "pixel_id": pid, "name": body.get("name") or ""}

    @flask.post("/connect/<client_id>/meta-pixel/disconnect")
    def meta_pixel_disconnect(client_id):
        state.require_key(client_id)
        with state.lock:
            state.store.db.execute("DELETE FROM meta_pixel_links WHERE client_id=?", (client_id,))
            state.store.db.commit()
        return {"connected": False}

    @flask.post("/meta/<client_id>/token")
    def meta_token_connect(client_id):
        """Connect Facebook & Instagram with a System User token (Business settings > System users > Generate token),
        the way agencies run client ad accounts. Works without Facebook Login and doesn't expire. Then the client picks
        the ad account, Page and Pixel exactly as after a login."""
        state.require_key(client_id)
        tok = re.sub(r"\s+", "", str((request.get_json(silent=True) or {}).get("token") or ""))
        if len(tok) < 50 or not tok.startswith("EA"):
            abort(400, "Paste the System User token (it starts with EAA): Business settings > System users > Generate new token.")
        try:
            assets = meta_connect.discover(state.meta_http, tok)
        except Exception as e:
            abort(400, "Meta didn't accept this token: " + redact(str(e))[:200])
        if not assets["ad_accounts"]:
            abort(400, "This token can't see any ad account. In Business settings > System users > Assign assets, give it the "
                       "ad account (full control), then generate the token again.")
        with state.lock:
            state.meta_conns.save(client_id, {"access_token": tok, "expires_at": None}, assets)
        log.info("%s connected Facebook with a system user token (%d ad accounts, %d pages)", client_id,
                 len(assets["ad_accounts"]), len(assets["pages"]))
        return {"connected": True, "ad_accounts": len(assets["ad_accounts"]), "pages": len(assets["pages"])}

    @flask.post("/meta/connect/<client_id>")
    def meta_connect_start(client_id):
        """Returns Facebook's approval page. The browser goes there next."""
        state.require_key(client_id)
        if not meta_connect.available():
            abort(503, "Connecting Facebook isn't switched on yet.")
        nonce = secrets.token_urlsafe(24)
        with state.lock:
            state.store.put_oauth_state(nonce, client_id, "meta", time.time())
        return bound({"url": meta_connect.authorize_url(nonce, public_url() + "/meta/callback")}, nonce)

    @flask.get("/meta/callback")
    def meta_callback():
        if request.args.get("error"):
            return meta_back("error", "Facebook connection was cancelled.")
        if not same_browser(request.args.get("state", "")):
            return meta_back("error", "Please start connecting Facebook from ProAds, in this same browser.")
        with state.lock:
            found = state.store.pop_oauth_state(request.args.get("state", ""))
        if not found or found[1] != "meta" or time.time() - found[2] > meta_connect.STATE_TTL:
            return meta_back("error", "This connect link expired. Please start again.")
        client_id = found[0]
        if not state.known(client_id) or not meta_connect.available():
            return meta_back("error", "Unknown ProAds account.")
        try:
            token = meta_connect.exchange_code(state.meta_http, request.args.get("code", ""), public_url() + "/meta/callback")
            assets = meta_connect.discover(state.meta_http, token["access_token"])
        except Exception as e:
            log.warning("meta connect failed for %s: %s", client_id, e)
            return meta_back("error", "Facebook did not finish the connection. Please try again.")
        if not assets["ad_accounts"]:
            return meta_back("error", "No ad account was shared. Connect again and tick your ad account.")
        with state.lock:
            state.meta_conns.save(client_id, token, assets)
        log.info("%s connected Facebook (%d ad accounts, %d pages)", client_id,
                 len(assets["ad_accounts"]), len(assets["pages"]))
        mail_bg(client_id, "connected", {"platform": "Facebook"})
        admin_note("Facebook connected: " + str(client_id), [f"Account: {client_id}"])
        return meta_back("connected")

    @flask.get("/meta/<client_id>")
    def meta_connection(client_id):
        state.require_key(client_id)
        with state.lock:
            return meta_connect.public_view(state.meta_conns.get(client_id))

    @flask.get("/meta/<client_id>/pixels")
    def meta_pixels(client_id):
        state.require_key(client_id)
        acct = request.args.get("ad_account", "")
        with state.lock:
            c = state.meta_conns.get(client_id)
        if not c or acct not in {a["id"] for a in c["assets"]["ad_accounts"]}:
            abort(400, "pick one of your connected ad accounts")
        try:
            return {"pixels": meta_connect.pixels(state.meta_http, meta_connect.decrypt(c["token"]), acct,
                                                  c["assets"].get("businesses") or [])}
        except meta_connect.ConnectError as e:
            abort(502, f"Meta: {e}")

    @flask.post("/meta/<client_id>/select")
    def meta_select(client_id):
        state.require_key(client_id)
        b = request.get_json(silent=True) or {}
        page_id = re.sub(r"[^\w]", "", str(b.get("page_id") or ""))
        with state.lock:
            c = state.meta_conns.get(client_id)
        if c and page_id and page_id not in {p["id"] for p in c["assets"]["pages"]}:
            try:                                     # a Page typed by ID: check it's really theirs
                page = meta_connect.lookup_page(state.meta_http, meta_connect.decrypt(c["token"]), page_id)
            except meta_connect.ConnectError:
                abort(400, "ProAds can't reach that Page. Make sure you're an admin of it, then Disconnect and "
                           "Connect with Facebook again and tick the Page.")
            with state.lock:
                state.meta_conns.add_page(client_id, page)
        b["page_id"] = page_id
        b["pixel_id"] = re.sub(r"[^\w]", "", str(b.get("pixel_id") or ""))
        try:
            with state.lock:
                state.meta_conns.select(client_id, b.get("ad_account") or "", b.get("page_id") or "",
                                        b.get("pixel_id") or "", b.get("send_sales", True) is not False)
        except meta_connect.ConnectError as e:
            abort(400, str(e))
        with state.lock:
            return meta_connect.public_view(state.meta_conns.get(client_id))

    @flask.post("/meta/<client_id>/disconnect")
    def meta_disconnect(client_id):
        """Forget the access and ask Facebook to remove ProAds' permission."""
        state.require_key(client_id)
        force = bool((request.get_json(silent=True) or {}).get("force"))
        with state.lock:
            live = [l for l in state.launches.list(client_id) if l["status"] == "ACTIVE"]
        s = state.ads_settings(client_id, is_admin(client_id))
        not_paused = []
        for l in live:
            try:
                if not s:
                    raise RuntimeError("no ad account selected")
                pub = meta_ads.Publisher(state.ads_http, s)
                pub.set_status(l, "PAUSED")
                if pub.status_of(l["campaign_id"]) not in ("PAUSED", "DELETED", "ARCHIVED"):
                    raise RuntimeError("Meta still shows it running")
                with state.lock:
                    state.launches.set_status(client_id, l["campaign_id"], "PAUSED")
            except Exception as e:
                log.warning("could not pause %s before disconnecting %s: %s", l["campaign_id"], client_id, e)
                not_paused.append({"campaign_id": l["campaign_id"], "name": l.get("name", ""), "error": str(e)[:200]})
        if not_paused and not force:
            resp = jsonify({"error": "Some campaigns are still running and couldn't be paused. Pause them in Ads Manager "
                                     "first: Meta keeps spending from your ad account even after you disconnect.",
                            "not_paused": not_paused, "can_force": True})
            resp.status_code = 409
            abort(resp)
        try:
            sync_spend(client_id, force=True)                 # last reading before access goes away
        except Exception as e:
            log.warning("final spend sync for %s failed: %s", client_id, e)
        with state.lock:
            for l in state.launches.list(client_id):            # verified paused: no spend after this moment
                if l["status"] != "ACTIVE" and l["campaign_id"] not in {x["campaign_id"] for x in not_paused}:
                    state.ledger.mark(client_id, l["campaign_id"], closed=True)
            token = state.meta_conns.token(client_id)
            state.meta_conns.delete(client_id)
        if token:
            def revoke():
                try:
                    http = state.meta_http
                    if http is None:
                        import requests as http
                    http.delete(f"https://graph.facebook.com/{meta_connect.settings()['version']}/me/permissions",
                                params={"access_token": token}, timeout=20)
                except Exception as e:
                    log.warning("could not revoke Facebook permission for %s: %s", client_id, e)
            threading.Thread(target=revoke, daemon=True).start()
        return {"connected": False, "paused": [l["campaign_id"] for l in live if l["campaign_id"] not in {x["campaign_id"] for x in not_paused}],
                "still_running": not_paused}

    # ---------------- Shopify app connection ----------------
    def public_url() -> str:
        configured = shopify_app.settings()["public_url"]
        if configured and "ezdevsoft" not in configured:
            return configured
        if configured:
            return "https://proads.procap.dev"
        proto = request.headers.get("X-Forwarded-Proto", request.scheme)
        return f"{proto}://{request.host}"

    def shop_from_domain(typed: str) -> Optional[str]:
        """A shop's own domain -> its .myshopify.com address. Every Shopify store answers /meta.json with it."""
        host = re.sub(r"^https?://", "", (typed or "").strip().lower()).split("/")[0]
        host = re.sub(r"^www\.", "", host)
        if not re.match(r"^[a-z0-9][a-z0-9\-.]*\.[a-z]{2,}$", host):
            return None
        for h in (host, "www." + host):
            try:
                raw, _, _ = media.safe_get(media_http(), f"https://{h}/meta.json", 200_000, media_resolver())
                found = shopify_app.normalize_shop(str(json.loads(raw.decode("utf-8", "replace")).get("myshopify_domain") or ""))
                if found:
                    log.info("%s is the Shopify store %s", host, found)
                    return found
            except Exception:
                continue
        return None

    @flask.post("/shopify/connect/<client_id>")
    def shopify_connect(client_id):
        """Returns Shopify's approval page for this store. The browser goes there next."""
        state.require_key(client_id)
        if not shopify_app.available():
            abort(503, "Shopify connection is not set up on this server yet "
                       "(needs SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET and PROADS_SECRET_KEY)")
        typed = (request.get_json(silent=True) or {}).get("shop", "")
        shop = shopify_app.normalize_shop(typed)
        if not shop:
            shop = shop_from_domain(typed)            # their own domain (bynawi.com): ask the store which Shopify it is
        if not shop:
            abort(400, "ProAds couldn't find a Shopify store at that address. Enter the shop's website (like yourshop.com) "
                       "or its Shopify address (your-store.myshopify.com, in Shopify: Settings > Domains).")
        owner = state.store.client_for_shop(shop)
        if owner and owner != client_id:
            abort(400, "This store is already connected to another ProAds account")
        nonce = secrets.token_urlsafe(24)
        with state.lock:
            state.store.put_oauth_state(nonce, client_id, shop, time.time())
        return bound({"url": shopify_app.authorize_url(shop, nonce, public_url() + "/shopify/callback")}, nonce)

    @flask.get("/shopify/callback")
    def shopify_callback():
        args = {k: v for k, v in request.args.items()}
        def back(result, message=""):
            q = urlencode({"shopify": result, **({"message": message} if message else {})})
            return redirect("/app#/upload?" + q)
        s = shopify_app.settings()
        if not shopify_app.available() or not shopify_app.verify_callback(args, s["client_secret"]):
            log.warning("shopify callback rejected: bad signature")
            return back("error", "Shopify's reply could not be verified. Please try again.")
        if not same_browser(args.get("state", "")):
            return back("error", "Please start connecting Shopify from ProAds, in this same browser.")
        with state.lock:
            found = state.store.pop_oauth_state(args.get("state", ""))
        shop = shopify_app.normalize_shop(args.get("shop", ""))
        if not found or time.time() - found[2] > shopify_app.STATE_TTL or shop != found[1]:
            return back("error", "This connect link expired or doesn't match. Please start again.")
        client_id = found[0]
        if not state.known(client_id):
            return back("error", "Unknown ProAds account.")
        try:
            tokens = shopify_app.exchange_code(state.shopify_http(), shop, args.get("code", ""))
        except Exception as e:
            log.warning("shopify token exchange failed for %s: %s", shop, e)
            return back("error", "Shopify did not finish the connection. Please try again.")
        if "orders" not in tokens["scope"]:
            return back("error", "Order access was not granted, so ProAds can't see sales.")
        with state.lock:
            state.store.save_shop(client_id, shop, shopify_app.encrypt(json.dumps(tokens)), tokens["scope"])
        state.start_shopify_import(client_id, register_webhooks=public_url() + "/webhooks/shopify-app")
        mail_bg(client_id, "connected", {"platform": "Shopify"})
        admin_note("Shopify connected: " + str(client_id), [f"Account: {client_id}"])
        return back("connected")

    @flask.post("/shopify/sync/<client_id>")
    def shopify_sync(client_id):
        state.require_key(client_id)
        if not state.store.shop_for(client_id):
            abort(400, "No Shopify store is connected")
        state.start_shopify_import(client_id)
        return {"started": True}

    @flask.post("/shopify/disconnect/<client_id>")
    def shopify_disconnect(client_id):
        """Forget the store's access. Orders already imported stay (delete is a separate request)."""
        state.require_key(client_id)
        with state.lock:
            state.store.delete_shop(client_id)
        return {"disconnected": True}

    @flask.post("/webhooks/shopify-app")
    def shopify_app_webhook():
        """Webhooks for stores connected through the app, signed with the app's secret."""
        body = request.get_data()
        s = shopify_app.settings()
        if not s["client_secret"] or not shopify_app.verify_webhook(
                body, request.headers.get("X-Shopify-Hmac-Sha256", ""), s["client_secret"]):
            abort(401, "bad signature")
        shop = shopify_app.normalize_shop(request.headers.get("X-Shopify-Shop-Domain", ""))
        client_id = state.store.client_for_shop(shop) if shop else None
        if not client_id or not state.known(client_id):
            return {"ignored": "store not connected"}
        topic = request.headers.get("X-Shopify-Topic", "")
        if topic == "app/uninstalled":
            with state.lock:
                state.store.delete_shop(client_id)
            return {"disconnected": True}
        try:
            payload = json.loads(body)
        except ValueError:
            abort(400, "invalid json")
        cfg = state.config(client_id)
        if topic.startswith("checkouts/"):
            with state.lock:
                return {"checkout": state.followups.checkout(client_id, payload)}
        return state.ingest(client_id, parse_shopify_webhook(topic, payload, client_id, cfg.get("costs", {})))

    @flask.post("/webhooks/shopify-compliance")
    def shopify_compliance():
        """Shopify's mandatory privacy webhooks."""
        body = request.get_data()
        s = shopify_app.settings()
        if not s["client_secret"] or not shopify_app.verify_webhook(
                body, request.headers.get("X-Shopify-Hmac-Sha256", ""), s["client_secret"]):
            abort(401, "bad signature")
        topic = request.headers.get("X-Shopify-Topic", "")
        try:
            payload = json.loads(body)
        except ValueError:
            abort(400, "invalid json")
        shop = shopify_app.normalize_shop(payload.get("shop_domain", "") or request.headers.get("X-Shopify-Shop-Domain", ""))
        client_id = state.store.client_for_shop(shop) if shop else None
        if topic == "customers/data_request":
            log.warning("PRIVACY: customer data request from %s (order ids %s). Reply to the merchant "
                        "with that customer's stored orders within 30 days.", shop, payload.get("orders_requested"))
            return {"received": True}
        if not client_id:
            return {"received": True, "note": "no data stored for this store"}
        with state.lock:
            if topic == "customers/redact":
                n = state.store.delete_payments(client_id, "shopify", shopify_app.compliance_customer_keys(payload))
            elif topic == "shop/redact":
                n = state.store.delete_payments(client_id, "shopify")
                state.store.delete_shop(client_id)
            else:
                return {"received": True}
            state.trained_at.pop(client_id, None)
        log.info("privacy %s for %s: %d records deleted", topic, shop, n)
        return {"received": True, "deleted": n}

    # ---------------- WhatsApp ----------------
    @flask.get("/webhooks/whatsapp")
    def whatsapp_verify():
        """Meta's one-time check when you save the webhook in the App Dashboard."""
        token = whatsapp.settings()["verify_token"]
        if (request.args.get("hub.mode") == "subscribe" and token
                and hmac.compare_digest(request.args.get("hub.verify_token", ""), token)):
            return request.args.get("hub.challenge", ""), 200, {"Content-Type": "text/plain"}
        abort(403, "verify token does not match PROADS_WHATSAPP_VERIFY_TOKEN")

    @flask.post("/webhooks/whatsapp")
    def whatsapp_webhook():
        body = request.get_data()
        if not whatsapp.verify_signature(body, request.headers.get("X-Hub-Signature-256", ""),
                                         whatsapp.settings()["app_secret"]):
            log.warning("rejected WhatsApp webhook: bad signature")
            abort(401, "bad signature")
        try:
            payload = json.loads(body)
        except ValueError:
            abort(400, "invalid json")
        seen = 0
        for msg in whatsapp.parse_webhook(payload):
            cid = state.waba_client(msg["waba_id"])
            if not cid or not msg["phone_hash"]:
                continue
            with state.lock:
                state.store.record_chat(cid, msg["phone_hash"], msg["at"], msg["referral"])
            seen += 1
        return {"received": seen}                  # always 200 for genuine events, so Meta doesn't retry

    @flask.get("/whatsapp/<client_id>")
    def whatsapp_report(client_id):
        """Ads -> WhatsApp chats -> buyers -> real value."""
        state.require_key(client_id)
        cfg = (state.config(client_id).get("whatsapp") or {})
        with state.lock:
            state.ensure_trained(client_id)
            eng = state.engine(client_id)
            sources = state.store.chats_by_source(client_id)
            recent = state.store.wa_conversions(client_id)
            sales: dict[str, dict] = {}
            for p in state.store.purchases(client_id):
                if (p.utm_content or "").startswith(("wa-ad:", "wa-post:")):
                    sid = p.utm_content.split(":", 1)[1]
                    refunded = state.store.refunded_amount(client_id, p.external_id)
                    keep = 1 - min(refunded / p.amount, 1.0) if p.amount else 0
                    s = sales.setdefault(sid, {"orders": 0, "buyers": set(), "revenue": 0.0, "real_value": 0.0})
                    s["orders"] += 1
                    s["buyers"].add(hash_phone(p.phone))
                    s["revenue"] += p.amount
                    s["real_value"] += eng.scorer.margin(p) * keep
        rows = []
        for src in sources:
            s = sales.get(src["source_id"], {})
            buyers = len(s.get("buyers", ()))
            rows.append({**src, "buyers": buyers, "orders": s.get("orders", 0),
                         "revenue": round(s.get("revenue", 0.0), 2), "real_value": round(s.get("real_value", 0.0), 2),
                         "chat_to_buyer": round(buyers / src["chats"], 3) if src["chats"] else 0.0})
        rows.sort(key=lambda r: (r["source_id"] == "", -r["real_value"], -r["chats"]))
        return {
            "setup": {"webhook_url": "/webhooks/whatsapp", "verify_token_set": bool(whatsapp.settings()["verify_token"]),
                      "app_secret_set": bool(whatsapp.settings()["app_secret"]), "waba_id": cfg.get("waba_id", ""),
                      "sending_to_meta": bool(cfg.get("live") and cfg.get("dataset_id") and cfg.get("access_token"))},
            "totals": {"chats": sum(r["chats"] for r in rows),
                       "from_ads": sum(r["chats"] for r in rows if r["source_type"] == "ad"),
                       "buyers": sum(r["buyers"] for r in rows), "real_value": round(sum(r["real_value"] for r in rows), 2)},
            "sources": rows, "recent_sales_reported": recent,
        }

    @flask.post("/tracking/<client_id>")
    def new_tracking(client_id):
        """A tracking link and promo code for one new post, saved so sales match it."""
        state.require_key(client_id)
        body = request.get_json(silent=True) or {}
        name = (body.get("post_name") or "").strip()
        platform = (body.get("platform") or "instagram").strip().lower()
        if not name:
            abort(400, "send JSON with a 'post_name'")
        if platform not in ("instagram", "tiktok", "facebook", "snapchat", "youtube", "whatsapp"):
            abort(400, "unknown platform")
        cfg = state.config(client_id)
        url = (body.get("url") or cfg.get("website") or "").strip()
        if url and not re.match(r"^https?://", url):
            url = "https://" + url
        post_id = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "post"
        link = tag_link(url, platform, post_id) if url else ""
        with state.lock:
            existing = {r["code"] for r in state.store.promos(client_id)}
            code = make_promo_code(post_id, prefix=name)
            while code in existing:
                code = make_promo_code(post_id, prefix=name)
            state.store.add_promo(client_id, code, platform, post_id, link)
            state.engine(client_id).promo_map[code] = (platform, post_id)
        return {"post_id": post_id, "platform": platform, "link": link, "code": code}

    @flask.get("/tracking/<client_id>")
    def list_tracking(client_id):
        state.require_key(client_id)
        with state.lock:
            return {"codes": state.store.promos(client_id)}

    @flask.errorhandler(403)
    @flask.errorhandler(429)
    @flask.errorhandler(409)
    @flask.errorhandler(401)
    @flask.errorhandler(400)
    @flask.errorhandler(404)
    @flask.errorhandler(502)
    @flask.errorhandler(503)
    def err(e):
        return jsonify({"error": e.description}), e.code

    @flask.errorhandler(Exception)
    def unexpected(e):
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            return jsonify({"error": e.description}), e.code
        ref = secrets.token_hex(3)
        log.exception("unexpected error %s on %s", ref, request.path)
        return jsonify({"error": f"Something broke on our side ({type(e).__name__}: {redact(str(e))[:160]}). Ref {ref}"}), 500

    if start_worker if start_worker is not None else os.environ.get("PAYSIGNAL_WORKER", "1") == "1":
        state.instant_meta = True
        _start_worker(state, int(os.environ.get("PAYSIGNAL_SYNC_SECONDS", "600")))
    return flask


MAIL_JOBS = ("billing_auto", "order_mails_all", "trial_mail_all", "plan_mails_all", "comeback_mails_all", "weekly_mails_all", "tiktok_watch_all", "tiktok_campaigns_all")


def _start_worker(state: App, every: int) -> None:
    """Background loop: every few minutes, send new payments of every client to Meta.
    Emails run in their own loop (first run 20 seconds after start, then every 2 minutes) so a restart or a slow sync never delays them."""
    def mail_loop():
        time.sleep(20)
        while True:
            for job in MAIL_JOBS:
                try:
                    if getattr(state, job, None):
                        getattr(state, job)()
                except Exception:
                    log.exception("%s failed", job)
            time.sleep(120)
    threading.Thread(target=mail_loop, daemon=True, name="mail-loop").start()
    def loop():
        while True:
            time.sleep(every)
            try:
                if getattr(state, "enforce_ads_trials", None):
                    state.enforce_ads_trials()
            except Exception:
                log.exception("ad test check failed")
            for job in ("sync_all_launch_status", "tiktok_push_all", "windsor_sync_all", "tiktok_ads_sync_all", "retry_meta_events", "stripe_sync_all", "sync_all_spend", "settle_due_periods", "bill_settled_fees", "recheck_billed_fees", "audience_sync_all", "digest_all", "news_auto"):
                try:
                    if getattr(state, job, None):
                        getattr(state, job)()
                except Exception:
                    log.exception("%s failed", job)
            for cid in sorted(set(state.clients) | set(state.meta_conns.all_clients())):
                try:
                    if not state.known(cid):
                        continue
                    res = state.sync_meta(cid)
                    if res["events"] or res["errors"]:
                        log.info("meta sync %s: %s", cid, res)
                except Exception:                      # one client's error never stops the others
                    log.exception("meta sync failed for %s", cid)
    threading.Thread(target=loop, daemon=True, name="meta-sync").start()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    port = int(os.environ.get("PORT", "8000"))
    create_app().run(host="0.0.0.0", port=port, threaded=True)
