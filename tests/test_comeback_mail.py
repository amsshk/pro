from paysignal import client_mail as cm, mailer
from paysignal.server import create_app


def test_next_step_and_timing():
    assert cm.next_step(False, False, False) == "store" and cm.next_step(True, False, False) == "ads"
    assert cm.next_step(True, True, False) == "campaign" and cm.next_step(True, True, True) is None
    assert cm.comeback_due(0.5, "store", False) is None                    # too new
    assert cm.comeback_due(1.2, "store", False) == "comeback_1" and cm.comeback_due(4, "ads", False) == "comeback_2"
    assert cm.comeback_due(8, "campaign", False) == "comeback_3" and cm.comeback_due(15, "store", False) is None
    assert cm.comeback_due(2, None, False) is None and cm.comeback_due(2, "store", True) is None   # finished or paid: nothing


def test_every_comeback_email_renders_with_its_step():
    for kind in ("comeback_1", "comeback_2", "comeback_3"):
        for step in ("store", "ads", "campaign"):
            subj, text, page = cm.render(kind, "Shop", {"step": step}, "https://x.test")
            assert subj and "https://x.test/app#/" in text and "Reply STOP" in page
    assert "#/assistant" in cm.render("comeback_1", "Shop", {"step": "campaign"}, "https://x.test")[1]


def _app(tmp_path, monkeypatch, sent):
    monkeypatch.setenv("SMTP_HOST", "smtp.x"); monkeypatch.setenv("SMTP_FROM", "ProAds <a@x.net>")
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.setattr(mailer, "send_checked", lambda to, s, t, html=None: (sent.append((to, s)) or True, ""))
    app = create_app({"pro": {"api_key": "admin-key-0123456789abc"}}, str(tmp_path / "t.db"), start_worker=False)
    st = app.extensions["paysignal"]
    cid = st.accounts.create({"name": "Newshop", "email": "n@shop.ae", "password": "pw-0123456789", "phone": "", "website": "", "currency": "AED"}, set())
    return st, cid


def age(st, cid, days):
    st.store.db.execute("UPDATE accounts SET created_at=datetime('now', ?) WHERE client_id=?", (f"-{days} days", cid))
    st.store.db.commit()


def test_new_signup_gets_each_reminder_once(tmp_path, monkeypatch):
    sent = []
    st, cid = _app(tmp_path, monkeypatch, sent)
    st.comeback_mails_all(); assert sent == []                              # signed up just now
    age(st, cid, 1.5); st.comeback_mails_all(); st.comeback_mails_all()
    assert [x[0] for x in sent] == ["n@shop.ae"] and len(sent) == 1         # once
    age(st, cid, 4); st.comeback_mails_all()
    assert len(sent) == 2
    age(st, cid, 30); st.comeback_mails_all()
    assert len(sent) == 2                                                    # old accounts are never mailed


def test_no_reminder_when_stopped(tmp_path, monkeypatch):
    sent = []
    st, cid = _app(tmp_path, monkeypatch, sent)
    age(st, cid, 1.5)
    st.client_mails.mark(cid, "comeback_stop", "1")
    st.comeback_mails_all()
    assert sent == []


def test_store_connected_still_gets_the_ads_step(tmp_path, monkeypatch):
    sent = []
    st, cid = _app(tmp_path, monkeypatch, sent)
    age(st, cid, 1.5)
    st.store.db.execute("INSERT INTO shopify_shops (client_id, shop, tokens, connected_at) VALUES (?, 'x.myshopify.com', '{}', 'now')", (cid,))
    st.store.db.commit()
    st.comeback_mails_all()
    assert len(sent) == 1 and "one step left" in sent[0][1]
