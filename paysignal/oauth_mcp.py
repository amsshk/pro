"""Sign-in for AI apps that connect over OAuth (Claude's "custom connector", for example).

The app registers itself, sends the person to ProAds' consent page, where they sign in, choose Read only or Full access
and press Allow. ProAds then hands the app a normal AI key (the same one Connect your AI makes), so everything the key may
do is already limited and can be removed under Connect your AI. Codes last 10 minutes and work once; PKCE (S256) is required."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from typing import Optional
from urllib.parse import urlsplit

CODE_SECONDS = 600


def _h(x: str) -> str:
    return hashlib.sha256(x.encode()).hexdigest()


def redirect_ok(uri: str) -> bool:
    """https anywhere, or http only on this computer (for local tools). No fragments, no credentials."""
    try:
        u = urlsplit(uri)
    except ValueError:
        return False
    if u.fragment or u.username or u.password or not u.netloc:
        return False
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1"))


class OAuthStore:
    def __init__(self, db):
        self.db = db
        self.db.execute("CREATE TABLE IF NOT EXISTS oauth_clients (client_id TEXT PRIMARY KEY, name TEXT NOT NULL,"
                        " redirect_uris TEXT NOT NULL, created_at INTEGER NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS oauth_codes (code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL,"
                        " redirect_uri TEXT NOT NULL, challenge TEXT NOT NULL, business TEXT NOT NULL, scope TEXT NOT NULL,"
                        " expires_at INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0)")
        self.db.commit()

    def register(self, name: str, redirect_uris: list) -> Optional[dict]:
        uris = [str(u) for u in (redirect_uris or []) if isinstance(u, str)][:5]
        if not uris or not all(redirect_ok(u) for u in uris):
            return None
        if self.db.execute("SELECT COUNT(*) FROM oauth_clients").fetchone()[0] >= 500:       # a flood of registrations: drop the oldest
            self.db.execute("DELETE FROM oauth_clients WHERE client_id IN (SELECT client_id FROM oauth_clients ORDER BY created_at LIMIT 100)")
        cid = "pc_" + secrets.token_urlsafe(18)
        name = (name or "AI app").strip()[:60] or "AI app"
        self.db.execute("INSERT INTO oauth_clients (client_id, name, redirect_uris, created_at) VALUES (?,?,?,?)",
                        (cid, name, json.dumps(uris), int(time.time())))
        self.db.commit()
        return {"client_id": cid, "name": name, "redirect_uris": uris}

    def client(self, client_id: str) -> Optional[dict]:
        r = self.db.execute("SELECT client_id, name, redirect_uris FROM oauth_clients WHERE client_id=?", (client_id or "",)).fetchone()
        return {"client_id": r[0], "name": r[1], "redirect_uris": json.loads(r[2])} if r else None

    def issue_code(self, client_id: str, redirect_uri: str, challenge: str, business: str, scope: str) -> str:
        code = secrets.token_urlsafe(32)
        self.db.execute("DELETE FROM oauth_codes WHERE expires_at < ?", (int(time.time()),))
        self.db.execute("INSERT INTO oauth_codes (code_hash, client_id, redirect_uri, challenge, business, scope, expires_at) VALUES (?,?,?,?,?,?,?)",
                        (_h(code), client_id, redirect_uri, challenge, business, "full" if scope == "full" else "read", int(time.time()) + CODE_SECONDS))
        self.db.commit()
        return code

    def redeem(self, code: str, client_id: str, redirect_uri: str, verifier: str) -> Optional[tuple[str, str, str]]:
        """(business, scope, app name) once, or None. A code that was already used or fails PKCE is dead afterwards."""
        row = self.db.execute("SELECT client_id, redirect_uri, challenge, business, scope, expires_at, used FROM oauth_codes WHERE code_hash=?",
                              (_h(code or ""),)).fetchone()
        if not row:
            return None
        self.db.execute("UPDATE oauth_codes SET used=1 WHERE code_hash=?", (_h(code),))
        self.db.commit()
        cid, uri, challenge, business, scope, exp, used = row
        if used or exp < time.time() or cid != client_id or uri != redirect_uri:
            return None
        digest = base64.urlsafe_b64encode(hashlib.sha256((verifier or "").encode()).digest()).rstrip(b"=").decode()
        if not (43 <= len(verifier or "") <= 128) or not secrets.compare_digest(digest, challenge):
            return None
        c = self.client(client_id)
        return business, scope, (c["name"] if c else "AI app")


CONSENT = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Connect to ProAds</title>
<style>
:root{color-scheme:light dark;--g:#4A7600;--line:#d9dccf;--bg:#fafaf7;--card:#fff;--t:#141414;--m:#5c5c5c;--soft:#eef5e1}
@media (prefers-color-scheme:dark){:root{--bg:#0e0e0e;--card:#1c1c1c;--t:#fff;--m:#aaa;--line:#333;--soft:#1f2a12;--g:#8fdc2f}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--t);font:15px/1.45 Inter,system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;padding:16px}
main{background:var(--card);border:1px solid var(--line);border-radius:20px;padding:28px;max-width:480px;width:100%;display:flex;flex-direction:column;gap:16px}
h1{margin:0;font-size:22px}p{margin:0;color:var(--m)}label.opt{display:flex;gap:10px;border:1px solid var(--line);border-radius:12px;padding:12px;cursor:pointer}
label.opt input{margin-top:4px}label.opt b{display:block}label.opt span{color:var(--m);font-size:13px}
input[type=email],input[type=password]{width:100%;min-height:44px;border:1px solid var(--line);border-radius:10px;padding:0 12px;background:transparent;color:var(--t);font:inherit}
button{min-height:46px;border-radius:12px;border:1px solid var(--line);background:transparent;color:var(--t);font:inherit;font-weight:600;cursor:pointer;padding:0 18px}
button.go{background:var(--g);border-color:var(--g);color:#fff}@media (prefers-color-scheme:dark){button.go{color:#0e0e0e}}
.row{display:flex;gap:10px;flex-wrap:wrap}.err{color:#b91c1c;font-size:14px;min-height:20px}.who{background:var(--soft);border-radius:10px;padding:10px 12px}
</style></head><body><main>
<div style="font-weight:700;font-size:18px;color:var(--g)">ProAds</div>
<h1 id="h"></h1>
<div id="login" hidden><p>Sign in to your ProAds account to continue.</p>
<form id="f" style="display:flex;flex-direction:column;gap:10px"><input type="email" id="e" placeholder="Email" autocomplete="username" required>
<input type="password" id="p" placeholder="Password" autocomplete="current-password" required><button class="go" type="submit">Sign in</button></form>
<p style="font-size:13px">Signed up with Google, Apple or Facebook? Open <a href="/app" target="_blank" rel="noopener">ProAds</a> and sign in there first, then come back to this page.</p></div>
<div id="ask" hidden><div class="who" id="who"></div>
<label class="opt"><input type="radio" name="s" value="read" checked><span><b>Read only (recommended)</b><span>It can read your results, campaigns and recent orders. It cannot change anything.</span></span></label>
<label class="opt"><input type="radio" name="s" value="full"><span><b>Full access</b><span>Also plan and publish campaigns (always created paused) and pause or resume them. Turning one on spends money and needs a confirmation. It can never change your settings, billing or code, send messages or see customer details.</span></span></label>
<p style="font-size:13px">You can remove this connection any time in ProAds under Connect your AI.</p>
<div class="row"><button class="go" id="ok">Allow</button><button id="no">Cancel</button></div></div>
<div class="err" id="err" role="alert"></div></main>
<script>
const P = __PARAMS__;
const $ = (i) => document.getElementById(i);
$("h").textContent = "Let " + P.app + " connect to your ProAds?";
let token = "";
try { const s = JSON.parse(localStorage.getItem("proads.session") || "null"); token = (s && s.key) || ""; } catch (e) {}
async function who() {
  if (!token) return false;
  try { const r = await fetch("/oauth/whoami", { headers: { "X-API-Key": token } }); if (!r.ok) return false;
    const d = await r.json(); $("who").textContent = "Signed in as " + d.name; return true; } catch (e) { return false; }
}
async function start() { if (await who()) { $("login").hidden = true; $("ask").hidden = false; } else { $("ask").hidden = true; $("login").hidden = false; } }
$("f").addEventListener("submit", async (ev) => { ev.preventDefault(); $("err").textContent = "";
  try { const r = await fetch("/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ login: $("e").value, password: $("p").value }) });
    const d = await r.json(); if (!r.ok) throw new Error(d.error || "Wrong email or password"); token = d.token; $("p").value = ""; await start();
  } catch (e) { $("err").textContent = e.message; } });
$("ok").addEventListener("click", async () => { $("ok").disabled = true; $("err").textContent = "";
  try { const r = await fetch("/oauth/approve", { method: "POST", headers: { "Content-Type": "application/json", "X-API-Key": token },
      body: JSON.stringify({ client_id: P.client_id, redirect_uri: P.redirect_uri, code_challenge: P.code_challenge, state: P.state, scope: document.querySelector("input[name=s]:checked").value }) });
    const d = await r.json(); if (!r.ok) throw new Error(d.error || "Could not connect"); location.href = d.redirect;
  } catch (e) { $("err").textContent = e.message; $("ok").disabled = false; } });
$("no").addEventListener("click", () => { const u = new URL(P.redirect_uri); u.searchParams.set("error", "access_denied"); if (P.state) u.searchParams.set("state", P.state); location.href = u.toString(); });
start();
</script></body></html>"""


def consent_page(params: dict) -> str:
    data = json.dumps(params).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return CONSENT.replace("__PARAMS__", data)
