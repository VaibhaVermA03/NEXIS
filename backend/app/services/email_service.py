"""Transactional email: provider adapters (SMTP / Brevo API / Resend API) and the NEXIS email templates.

Design rules
  * Sending NEVER raises into the caller: a mail outage must not break signup, login or the forgot-password response.
    Failures are logged (provider + a short safe reason) and reported through the boolean return value.
  * Tokens, links, message bodies, API keys and SMTP passwords are NEVER logged. Recipients are logged masked.
  * Links are built only from the server-side FRONTEND_URL setting, never from request input (no open redirect).
  * The functions here are synchronous (smtplib / httpx.post) and are meant to run in FastAPI BackgroundTasks, i.e. in
    the thread pool after the HTTP response has been sent, so the request latency does not depend on the mail provider.
"""
from __future__ import annotations

import html
import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr
from urllib.parse import quote, urlparse

import httpx

from app.core.config import Settings, get_settings

log = logging.getLogger("nexis.email")

SEND_TIMEOUT_SECONDS = 15
BREVO_URL = "https://api.brevo.com/v3/smtp/email"
RESEND_URL = "https://api.resend.com/emails"


class EmailDeliveryError(Exception):
    """Internal: a provider rejected or could not deliver a message. The message must be safe to log."""


@dataclass(frozen=True)
class Mail:
    to: str
    to_name: str
    subject: str
    text: str
    html: str


# ----------------------------------------------------------------------------------------------- helpers
def _one_line(value: str) -> str:
    """Header values must never contain line breaks (header injection)."""
    return " ".join(str(value).replace("\r", " ").replace("\n", " ").split())


def _mask(address: str) -> str:
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def frontend_base(settings: Settings | None = None) -> str | None:
    """FRONTEND_URL normalised, or None when it is not a plain http(s) origin."""
    s = settings or get_settings()
    parsed = urlparse((s.frontend_url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"


def build_link(path: str, token: str, settings: Settings | None = None) -> str | None:
    """Absolute link into the SPA, e.g. build_link('/reset-password', token). Token goes in the query string."""
    base = frontend_base(settings)
    if base is None:
        return None
    return f"{base}{path}?token={quote(token, safe='')}"


def _api_error(resp: httpx.Response) -> str:
    detail = ""
    try:
        data = resp.json()
        if isinstance(data, dict):
            detail = str(data.get("message") or data.get("error") or data.get("name") or "")
    except ValueError:
        pass
    return f"HTTP {resp.status_code}" + (f": {_one_line(detail)[:200]}" if detail else "")


# ----------------------------------------------------------------------------------------------- providers
def _send_smtp(mail: Mail, s: Settings) -> None:
    msg = EmailMessage()
    msg["Subject"] = _one_line(mail.subject)
    msg["From"] = formataddr((_one_line(s.email_from_name), s.email_from_email))
    msg["To"] = formataddr((_one_line(mail.to_name), mail.to))
    msg.set_content(mail.text)
    msg.add_alternative(mail.html, subtype="html")
    context = ssl.create_default_context()
    if s.smtp_security == "ssl":
        server: smtplib.SMTP = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=SEND_TIMEOUT_SECONDS, context=context)
    else:
        server = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=SEND_TIMEOUT_SECONDS)
    with server:
        if s.smtp_security == "starttls":
            server.starttls(context=context)
        if s.smtp_user and s.smtp_pass:
            server.login(s.smtp_user, s.smtp_pass)
        server.send_message(msg)


def _send_brevo(mail: Mail, s: Settings) -> None:
    resp = httpx.post(
        BREVO_URL, timeout=SEND_TIMEOUT_SECONDS,
        headers={"api-key": s.brevo_api_key or "", "accept": "application/json"},
        json={"sender": {"name": _one_line(s.email_from_name), "email": s.email_from_email},
              "to": [{"email": mail.to, "name": _one_line(mail.to_name)}],
              "subject": _one_line(mail.subject), "htmlContent": mail.html, "textContent": mail.text})
    if resp.status_code >= 300:
        raise EmailDeliveryError(_api_error(resp))


def _send_resend(mail: Mail, s: Settings) -> None:
    resp = httpx.post(
        RESEND_URL, timeout=SEND_TIMEOUT_SECONDS,
        headers={"Authorization": f"Bearer {s.resend_api_key}", "accept": "application/json"},
        json={"from": formataddr((_one_line(s.email_from_name), s.email_from_email)),
              "to": [mail.to], "subject": _one_line(mail.subject), "html": mail.html, "text": mail.text})
    if resp.status_code >= 300:
        raise EmailDeliveryError(_api_error(resp))


_PROVIDERS = {"smtp": _send_smtp, "brevo": _send_brevo, "resend": _send_resend}


def send_mail(mail: Mail) -> bool:
    """Deliver one message with the configured provider. Returns True if the provider accepted it; never raises."""
    s = get_settings()
    if not s.email_configured:
        log.warning("Email not sent to %s: no email provider is configured.", _mask(mail.to))
        return False
    try:
        _PROVIDERS[s.email_provider](mail, s)
    except EmailDeliveryError as exc:
        log.error("Email delivery failed (provider=%s, to=%s): %s", s.email_provider, _mask(mail.to), exc)
        return False
    except (smtplib.SMTPException, httpx.HTTPError, OSError, ssl.SSLError, ValueError) as exc:
        # Only the exception TYPE is logged: messages from SMTP/HTTP libraries can echo server banners or URLs.
        log.error("Email delivery failed (provider=%s, to=%s): %s", s.email_provider, _mask(mail.to),
                  type(exc).__name__)
        return False
    log.info("Email accepted by provider=%s for %s", s.email_provider, _mask(mail.to))
    return True


# ----------------------------------------------------------------------------------------------- templates
_BG, _CARD, _TEXT, _MUTED, _BORDER, _GREEN, _ON_GREEN = "#f4f6f4", "#ffffff", "#101410", "#5b605b", "#e2e6e2", "#54c750", "#060c06"


def _render_html(preheader: str, heading: str, paragraphs: list[str], button_label: str, link: str, footer: str) -> str:
    esc = html.escape
    body = "".join(f'<p style="margin:0 0 16px;font-size:15px;line-height:24px;color:{_TEXT};">{esc(p)}</p>' for p in paragraphs)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(heading)}</title></head>
<body style="margin:0;padding:0;background:{_BG};">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;">{esc(preheader)}</div>
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:{_BG};padding:32px 12px;">
<tr><td align="center">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:520px;background:{_CARD};border:1px solid {_BORDER};border-radius:14px;">
<tr><td style="padding:32px 32px 8px;font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;">
<p style="margin:0 0 20px;font-size:13px;font-weight:700;letter-spacing:0.18em;color:{_TEXT};">NEXIS</p>
<h1 style="margin:0 0 16px;font-size:22px;line-height:30px;color:{_TEXT};">{esc(heading)}</h1>
{body}
<p style="margin:24px 0;"><a href="{esc(link, quote=True)}" style="display:inline-block;background:{_GREEN};color:{_ON_GREEN};font-weight:600;font-size:15px;text-decoration:none;padding:12px 22px;border-radius:10px;">{esc(button_label)}</a></p>
<p style="margin:0 0 6px;font-size:13px;line-height:20px;color:{_MUTED};">Button not working? Copy this link into your browser:</p>
<p style="margin:0 0 20px;font-size:13px;line-height:20px;word-break:break-all;"><a href="{esc(link, quote=True)}" style="color:{_MUTED};">{esc(link)}</a></p>
</td></tr>
<tr><td style="padding:16px 32px 28px;border-top:1px solid {_BORDER};font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;font-size:12px;line-height:18px;color:{_MUTED};">{esc(footer)}</td></tr>
</table></td></tr></table></body></html>"""


def build_verification_mail(to: str, name: str, link: str, hours: int) -> Mail:
    first = (name or "there").split()[0]
    lines = [f"Hi {first},", "Welcome to NEXIS. Please confirm that this is your email address to finish setting up your account.",
             f"This link works once and expires in {hours} hours."]
    footer = "If you did not create a NEXIS account, you can safely ignore this email."
    text = "\n\n".join(lines) + f"\n\nConfirm your email: {link}\n\n{footer}\n"
    return Mail(to, name, "Confirm your email for NEXIS", text,
                _render_html("Confirm your email address to finish setting up NEXIS.", "Confirm your email", lines,
                             "Confirm email", link, footer))


def build_password_reset_mail(to: str, name: str, link: str, minutes: int) -> Mail:
    first = (name or "there").split()[0]
    lines = [f"Hi {first},", "We received a request to reset the password for your NEXIS account.",
             f"Use the button below to choose a new password. This link works once and expires in {minutes} minutes."]
    footer = ("If you did not request this, you can ignore this email: your password will not change. "
              "Resetting a password signs out all other sessions.")
    text = "\n\n".join(lines) + f"\n\nReset your password: {link}\n\n{footer}\n"
    return Mail(to, name, "Reset your NEXIS password", text,
                _render_html("Reset your NEXIS password.", "Reset your password", lines, "Reset password", link, footer))


# ----------------------------------------------------------------------------------------------- public API
def send_verification_email(to: str, name: str, token: str) -> bool:
    s = get_settings()
    link = build_link("/verify-email", token, s)
    if link is None:
        log.error("Verification email not sent: FRONTEND_URL is not a valid http(s) URL.")
        return False
    return send_mail(build_verification_mail(to, name, link, s.email_verify_token_hours))


def send_password_reset_email(to: str, name: str, token: str) -> bool:
    s = get_settings()
    link = build_link("/reset-password", token, s)
    if link is None:
        log.error("Password reset email not sent: FRONTEND_URL is not a valid http(s) URL.")
        return False
    return send_mail(build_password_reset_mail(to, name, link, s.password_reset_token_minutes))