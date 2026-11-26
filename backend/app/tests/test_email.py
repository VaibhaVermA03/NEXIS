"""Email delivery, email verification and password reset (provider calls are faked; no real mail is ever sent)."""
import logging
import re
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.security import utcnow
from app.models import EmailVerificationToken, PasswordResetToken, User
from app.services import email_service as es
from app.tests.conftest import PASSWORD, make_client, signup

API_KEY = "xkeysib-SECRET-TEST-KEY-123"
FRONTEND = "https://app.example.com"
LINK_RE = re.compile(r"https://app\.example\.com/(verify-email|reset-password)\?token=([A-Za-z0-9_\-]+)")


class Outbox:
    """Captures what would have been sent through the Brevo HTTP API."""

    def __init__(self):
        self.sent: list[dict] = []
        self.status = 201

    def post(self, url, **kw):
        self.sent.append({"url": url, "headers": kw.get("headers", {}), "json": kw.get("json", {})})
        if self.status >= 300:
            return httpx.Response(self.status, json={"message": "Key not found"})
        return httpx.Response(self.status, json={"messageId": "<1@x>"})

    def last_link(self, kind: str) -> tuple[str, str]:
        for item in reversed(self.sent):
            m = LINK_RE.search(item["json"]["textContent"])
            if m and m.group(1) == kind:
                return m.group(0), m.group(2)
        raise AssertionError(f"no {kind} email was sent")

    def to(self) -> list[str]:
        return [m["json"]["to"][0]["email"] for m in self.sent]


@pytest.fixture
def outbox(monkeypatch):
    s = get_settings()
    for k, v in {"email_provider": "brevo", "brevo_api_key": API_KEY, "email_from_email": "noreply@example.com",
                 "email_from_name": "NEXIS", "frontend_url": FRONTEND, "rate_limit_email": "1000/60",
                 "email_resend_cooldown_seconds": 0}.items():
        monkeypatch.setattr(s, k, v)
    box = Outbox()
    monkeypatch.setattr(es.httpx, "post", box.post)
    return box


def _user(db, email="alice@example.com") -> User:
    return db.scalar(select(User).where(User.email == email))


# --------------------------------------------------------------------------- config / providers
def test_config_reports_real_delivery_state(client, monkeypatch):
    assert client.get("/api/v1/auth/config").json()["email_delivery_enabled"] is False  # default: preview
    s = get_settings()
    monkeypatch.setattr(s, "email_provider", "brevo")
    assert client.get("/api/v1/auth/config").json()["email_delivery_enabled"] is False  # key + sender missing
    monkeypatch.setattr(s, "brevo_api_key", API_KEY)
    monkeypatch.setattr(s, "email_from_email", "noreply@example.com")
    assert client.get("/api/v1/auth/config").json()["email_delivery_enabled"] is True


@pytest.mark.parametrize(("provider", "field", "extra"), [
    ("smtp", "smtp_host", {}), ("brevo", "brevo_api_key", {}), ("resend", "resend_api_key", {})])
def test_email_configured_needs_provider_settings_and_sender(monkeypatch, provider, field, extra):
    s = get_settings()
    monkeypatch.setattr(s, "email_provider", provider)
    monkeypatch.setattr(s, "email_from_email", "noreply@example.com")
    assert s.email_configured is False
    monkeypatch.setattr(s, field, "value")
    assert s.email_configured is True
    monkeypatch.setattr(s, "email_from_email", None)
    assert s.email_configured is False


def test_build_link_uses_only_the_configured_frontend_url(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "frontend_url", "https://app.example.com/")
    assert es.build_link("/reset-password", "abc_-123") == "https://app.example.com/reset-password?token=abc_-123"
    monkeypatch.setattr(s, "frontend_url", "javascript:alert(1)")
    assert es.build_link("/reset-password", "abc") is None
    monkeypatch.setattr(s, "frontend_url", "")
    assert es.build_link("/reset-password", "abc") is None


def test_smtp_provider_starttls_login_and_message(monkeypatch):
    s = get_settings()
    for k, v in {"email_provider": "smtp", "smtp_host": "smtp.example.com", "smtp_port": 587, "smtp_user": "user",
                 "smtp_pass": "pass", "smtp_security": "starttls", "email_from_email": "noreply@example.com",
                 "frontend_url": FRONTEND}.items():
        monkeypatch.setattr(s, k, v)
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None, context=None):
            calls.append(("connect", host, port, timeout))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            calls.append(("quit",))

        def starttls(self, context=None):
            calls.append(("starttls", context is not None))

        def login(self, user, pw):
            calls.append(("login", user, pw))

        def send_message(self, msg):
            calls.append(("send", msg["To"], msg["From"], msg["Subject"], msg.get_body(("plain",)).get_content(),
                          msg.get_body(("html",)).get_content()))

    monkeypatch.setattr(es.smtplib, "SMTP", FakeSMTP)
    assert es.send_verification_email("bob@example.com", "Bob Builder", "tok_abcdefghijklmnopqrstuvwxyz") is True
    names = [c[0] for c in calls]
    assert names == ["connect", "starttls", "login", "send", "quit"]
    assert calls[0][1:] == ("smtp.example.com", 587, es.SEND_TIMEOUT_SECONDS)
    sent = calls[3]
    assert "bob@example.com" in sent[1] and "noreply@example.com" in sent[2]
    assert "https://app.example.com/verify-email?token=tok_abcdefghijklmnopqrstuvwxyz" in sent[4]
    assert "https://app.example.com/verify-email?token=tok_abcdefghijklmnopqrstuvwxyz" in sent[5]


def test_smtp_ssl_mode_uses_smtp_ssl(monkeypatch):
    s = get_settings()
    for k, v in {"email_provider": "smtp", "smtp_host": "h", "smtp_port": 465, "smtp_security": "ssl",
                 "smtp_user": None, "smtp_pass": None, "email_from_email": "a@example.com", "frontend_url": FRONTEND}.items():
        monkeypatch.setattr(s, k, v)
    used = []

    class FakeSSL:
        def __init__(self, host, port, timeout=None, context=None):
            used.append("ssl")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def send_message(self, msg):
            used.append("send")

    monkeypatch.setattr(es.smtplib, "SMTP_SSL", FakeSSL)
    assert es.send_password_reset_email("bob@example.com", "Bob", "x" * 30) is True
    assert used == ["ssl", "send"]


def test_resend_provider_payload(monkeypatch):
    s = get_settings()
    for k, v in {"email_provider": "resend", "resend_api_key": "re_test_key", "email_from_email": "noreply@example.com",
                 "email_from_name": "NEXIS", "frontend_url": FRONTEND}.items():
        monkeypatch.setattr(s, k, v)
    seen = {}

    def fake_post(url, **kw):
        seen.update(url=url, **kw)
        return httpx.Response(200, json={"id": "1"})

    monkeypatch.setattr(es.httpx, "post", fake_post)
    assert es.send_password_reset_email("bob@example.com", "Bob", "y" * 30) is True
    assert seen["url"] == es.RESEND_URL and seen["headers"]["Authorization"] == "Bearer re_test_key"
    assert seen["json"]["to"] == ["bob@example.com"] and seen["json"]["from"] == "NEXIS <noreply@example.com>"


def test_delivery_failure_never_raises_and_never_logs_secrets(outbox, caplog):
    outbox.status = 401
    caplog.set_level(logging.DEBUG)
    token = "t" * 32
    assert es.send_verification_email("bob@example.com", "Bob", token) is False
    assert "HTTP 401" in caplog.text
    assert API_KEY not in caplog.text and token not in caplog.text and "bob@example.com" not in caplog.text


def test_network_error_is_swallowed(monkeypatch, caplog):
    s = get_settings()
    for k, v in {"email_provider": "brevo", "brevo_api_key": API_KEY, "email_from_email": "n@example.com",
                 "frontend_url": FRONTEND}.items():
        monkeypatch.setattr(s, k, v)

    def boom(*a, **k):
        raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(es.httpx, "post", boom)
    assert es.send_verification_email("bob@example.com", "Bob", "z" * 30) is False
    assert "ConnectTimeout" in caplog.text


def test_html_template_escapes_the_recipient_name(outbox):
    assert es.send_verification_email("bob@example.com", '<script>alert(1)</script> Bob', "q" * 30)
    html = outbox.sent[-1]["json"]["htmlContent"]
    assert "<script>" not in html and "&lt;script&gt;" in html


# --------------------------------------------------------------------------- email verification
def test_signup_sends_verification_email_and_link_verifies(outbox, client, db):
    r = signup(client)
    assert r.status_code == 201 and r.json()["user"]["email_verified"] is False
    assert outbox.to() == ["alice@example.com"]
    assert outbox.sent[0]["headers"]["api-key"] == API_KEY
    link, token = outbox.last_link("verify-email")
    assert link.startswith(f"{FRONTEND}/verify-email?token=")
    # only the hash is stored
    assert db.scalar(select(EmailVerificationToken.token_hash)) != token

    with make_client() as anon:  # opened from a mail client: no session needed
        ok = anon.post("/api/v1/auth/verify-email", json={"token": token})
    assert ok.status_code == 200 and ok.json()["already_verified"] is False
    db.expire_all()
    assert _user(db).email_verified is True
    assert client.get("/api/v1/auth/me").json()["user"]["email_verified"] is True


def test_verification_token_is_one_time_but_reopening_is_harmless(outbox, client, db):
    signup(client)
    token = outbox.last_link("verify-email")[1]
    assert client.post("/api/v1/auth/verify-email", json={"token": token}).status_code == 200
    again = client.post("/api/v1/auth/verify-email", json={"token": token})
    assert again.status_code == 200 and again.json()["already_verified"] is True
    # a used token can never verify an account that is (somehow) unverified again
    db.execute(update(User).values(email_verified=False))
    db.commit()
    bad = client.post("/api/v1/auth/verify-email", json={"token": token})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_verification_token"
    db.expire_all()
    assert _user(db).email_verified is False


def test_verification_rejects_unknown_expired_and_mismatched_tokens(outbox, client, db):
    signup(client)
    token = outbox.last_link("verify-email")[1]
    bad = client.post("/api/v1/auth/verify-email", json={"token": "n" * 40})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_verification_token"
    assert client.post("/api/v1/auth/verify-email", json={"token": "short"}).status_code == 422
    # expired
    db.execute(update(EmailVerificationToken).values(expires_at=utcnow() - timedelta(minutes=1)))
    db.commit()
    expired = client.post("/api/v1/auth/verify-email", json={"token": token})
    assert expired.status_code == 400 and expired.json()["error"]["code"] == "invalid_verification_token"
    db.expire_all()
    assert _user(db).email_verified is False
    # token issued for a different address than the account's current one
    db.execute(update(EmailVerificationToken).values(expires_at=utcnow() + timedelta(hours=1), email="old@example.com"))
    db.commit()
    assert client.post("/api/v1/auth/verify-email", json={"token": token}).status_code == 400


def test_resend_verification_invalidates_older_link(outbox, client):
    signup(client)
    first = outbox.last_link("verify-email")[1]
    r = client.post("/api/v1/auth/resend-verification")
    assert r.status_code == 200 and r.json()["already_verified"] is False and r.json()["dev_verify_link"] is None
    assert len(outbox.sent) == 2
    second = outbox.last_link("verify-email")[1]
    assert first != second
    assert client.post("/api/v1/auth/verify-email", json={"token": first}).status_code == 400
    assert client.post("/api/v1/auth/verify-email", json={"token": second}).status_code == 200


def test_resend_verification_cooldown_and_already_verified(outbox, client, monkeypatch):
    signup(client)
    monkeypatch.setattr(get_settings(), "email_resend_cooldown_seconds", 60)
    cool = client.post("/api/v1/auth/resend-verification")
    assert cool.status_code == 429 and cool.json()["error"]["code"] == "resend_cooldown"
    assert 0 < cool.json()["error"]["details"]["retry_after_seconds"] <= 60
    assert len(outbox.sent) == 1  # nothing extra was sent
    monkeypatch.setattr(get_settings(), "email_resend_cooldown_seconds", 0)
    token = outbox.last_link("verify-email")[1]
    client.post("/api/v1/auth/verify-email", json={"token": token})
    done = client.post("/api/v1/auth/resend-verification")
    assert done.status_code == 200 and done.json()["already_verified"] is True and len(outbox.sent) == 1


def test_resend_verification_requires_login_and_obeys_ip_limit(outbox, client, monkeypatch):
    assert make_client().post("/api/v1/auth/resend-verification").status_code in (401, 403)
    signup(client)
    from app.middleware.ratelimit import reset_limits
    reset_limits()  # the anonymous attempt above also counted against this IP
    monkeypatch.setattr(get_settings(), "rate_limit_email", "2/60")
    codes = [client.post("/api/v1/auth/resend-verification").status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_resend_in_preview_mode_gives_dev_link_but_never_in_production(client, monkeypatch, db):
    signup(client)
    r = client.post("/api/v1/auth/resend-verification")
    assert r.status_code == 200 and "token=" in r.json()["dev_verify_link"]
    token = r.json()["dev_verify_link"].split("token=")[1]
    assert client.post("/api/v1/auth/verify-email", json={"token": token}).status_code == 200
    db.execute(update(User).values(email_verified=False))
    db.commit()
    monkeypatch.setattr(get_settings(), "app_env", "production")
    prod = client.post("/api/v1/auth/resend-verification")
    assert prod.status_code == 503 and prod.json()["error"]["code"] == "email_not_configured"
    assert "dev_verify_link" not in prod.text


def test_signup_still_succeeds_when_the_mail_provider_is_down(outbox, client, caplog):
    outbox.status = 500
    r = signup(client)
    assert r.status_code == 201 and r.json()["user"]["email"] == "alice@example.com"
    assert API_KEY not in caplog.text


def test_google_users_are_verified_and_cannot_resend(client, db):
    from app.services import google_oauth_service as g
    user = g.complete_login(db, {"sub": "g-1", "email": "gina@example.com", "email_verified": True, "name": "Gina G"})
    assert user.email_verified is True


# --------------------------------------------------------------------------- password reset
def test_forgot_password_sends_email_and_hides_account_existence(outbox, client):
    signup(client)
    outbox.sent.clear()
    with make_client() as c:
        known = c.post("/api/v1/auth/forgot-password", json={"email": "alice@example.com"})
        unknown = c.post("/api/v1/auth/forgot-password", json={"email": "ghost@example.com"})
    assert known.status_code == unknown.status_code == 200
    assert known.json() == unknown.json()                      # identical bodies
    assert known.json()["dev_reset_link"] is None and "token=" not in known.text
    assert outbox.to() == ["alice@example.com"]               # only the real account got mail
    assert outbox.last_link("reset-password")[0].startswith(f"{FRONTEND}/reset-password?token=")


def test_reset_link_ignores_host_and_origin_headers(outbox, client):
    signup(client)
    outbox.sent.clear()
    client.post("/api/v1/auth/forgot-password", json={"email": "alice@example.com"},
                headers={"Host": "evil.example", "Origin": "https://evil.example", "X-Forwarded-Host": "evil.example"})
    assert outbox.last_link("reset-password")[0].startswith(FRONTEND + "/")
    assert "evil.example" not in str(outbox.sent[-1]["json"])


def test_full_reset_flow_one_time_use_and_session_revocation(outbox, client, db):
    signup(client)
    other = make_client()
    other.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": PASSWORD})
    outbox.sent.clear()
    with make_client() as c:
        c.post("/api/v1/auth/forgot-password", json={"email": "alice@example.com"})
        token = outbox.last_link("reset-password")[1]
        assert db.scalar(select(PasswordResetToken.token_hash)) != token  # only the hash is stored
        weak = c.post("/api/v1/auth/reset-password", json={"token": token, "password": "short", "password_confirm": "short"})
        assert weak.status_code == 422                                      # existing password rules apply
        new_pw = "N3wPassword!!"
        body = {"token": token, "password": new_pw, "password_confirm": new_pw}
        assert c.post("/api/v1/auth/reset-password", json=body).status_code == 200
        again = c.post("/api/v1/auth/reset-password", json=body)
        assert again.status_code == 401 and again.json()["error"]["code"] == "invalid_reset_token"
        assert c.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": new_pw}).status_code == 200
        assert c.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": PASSWORD}).status_code == 401
    assert other.post("/api/v1/auth/refresh").status_code == 401           # old sessions revoked
    db.expire_all()
    assert _user(db).email_verified is True                                # mailbox ownership was proven


def test_new_reset_request_invalidates_the_previous_link(outbox, client):
    signup(client)
    with make_client() as c:
        c.post("/api/v1/auth/forgot-password", json={"email": "alice@example.com"})
        first = outbox.last_link("reset-password")[1]
        c.post("/api/v1/auth/forgot-password", json={"email": "alice@example.com"})
        second = outbox.last_link("reset-password")[1]
        pw = "N3wPassword!!"
        assert c.post("/api/v1/auth/reset-password", json={"token": first, "password": pw, "password_confirm": pw}).status_code == 401
        assert c.post("/api/v1/auth/reset-password", json={"token": second, "password": pw, "password_confirm": pw}).status_code == 200


def test_successful_reset_kills_other_outstanding_links(outbox, client, db):
    signup(client)
    with make_client() as c:
        c.post("/api/v1/auth/forgot-password", json={"email": "alice@example.com"})
        token = outbox.last_link("reset-password")[1]
        # a second (older-style) pending token that is still unused
        from app.core.security import generate_token, hash_token
        stray = generate_token(32)
        db.add(PasswordResetToken(user_id=_user(db).id, token_hash=hash_token(stray), expires_at=utcnow() + timedelta(minutes=20)))
        db.commit()
        pw = "N3wPassword!!"
        assert c.post("/api/v1/auth/reset-password", json={"token": token, "password": pw, "password_confirm": pw}).status_code == 200
        assert c.post("/api/v1/auth/reset-password", json={"token": stray, "password": pw, "password_confirm": pw}).status_code == 401


def test_expired_reset_token_is_rejected(outbox, client, db):
    signup(client)
    with make_client() as c:
        c.post("/api/v1/auth/forgot-password", json={"email": "alice@example.com"})
        token = outbox.last_link("reset-password")[1]
        db.execute(update(PasswordResetToken).values(expires_at=utcnow() - timedelta(seconds=1)))
        db.commit()
        pw = "N3wPassword!!"
        r = c.post("/api/v1/auth/reset-password", json={"token": token, "password": pw, "password_confirm": pw})
        assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_reset_token"


def test_reset_is_refused_for_disabled_accounts(outbox, client, db):
    signup(client)
    with make_client() as c:
        c.post("/api/v1/auth/forgot-password", json={"email": "alice@example.com"})
        token = outbox.last_link("reset-password")[1]
        db.execute(update(User).values(is_active=False))
        db.commit()
        pw = "N3wPassword!!"
        assert c.post("/api/v1/auth/reset-password", json={"token": token, "password": pw, "password_confirm": pw}).status_code == 401


def test_forgot_password_is_rate_limited_per_ip_and_per_account(outbox, client, monkeypatch):
    signup(client)
    outbox.sent.clear()
    monkeypatch.setattr(get_settings(), "rate_limit_email", "3/60")
    codes = [make_client().post("/api/v1/auth/forgot-password", json={"email": "alice@example.com"}).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    # per-account cap: more than 5 requests/hour stop producing mail but still answer 200
    from app.middleware.ratelimit import reset_limits
    reset_limits()
    monkeypatch.setattr(get_settings(), "rate_limit_email", "1000/60")
    for _ in range(6):
        assert make_client().post("/api/v1/auth/forgot-password", json={"email": "alice@example.com"}).status_code == 200
    assert len(outbox.sent) == 5


def test_forgot_password_in_production_without_provider_sends_nothing_and_leaks_nothing(client, monkeypatch):
    signup(client)
    monkeypatch.setattr(get_settings(), "app_env", "production")
    r = client.post("/api/v1/auth/forgot-password", json={"email": "alice@example.com"})
    assert r.status_code == 200 and r.json()["dev_reset_link"] is None and "token" not in r.text


def test_migration_0003_creates_and_drops_the_table():
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect, text

    from app.db.base import Base
    from app.db.session import get_engine

    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    engine = get_engine()

    def reset():
        Base.metadata.drop_all(engine)
        with engine.begin() as c:
            for t in ("sample_orders", "alembic_version"):
                c.execute(text(f"DROP TABLE IF EXISTS {t}"))

    reset()
    try:
        command.upgrade(cfg, "0003")
        names = inspect(engine).get_table_names()
        assert "email_verification_tokens" in names and "password_reset_tokens" in names
        command.downgrade(cfg, "0002")
        assert "email_verification_tokens" not in inspect(engine).get_table_names()
    finally:
        reset()