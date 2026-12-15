"""Authentication and user management for Lumen.

Uses standard library hashlib.pbkdf2_hmac with random salts for secure,
dependency-free password hashing, plus GitHub-style email verification,
OTP login, password recovery, and developer sandbox fallback.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import smtplib
import socket
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

import streamlit as st

import db

ITERATIONS = 120_000
HASH_ALGO = "sha256"


# ----------------------------------------------------------------------------- Password Hashing
def hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
    """Hash a password with PBKDF2-HMAC-SHA256."""
    salt_bytes = salt if salt is not None else os.urandom(16)
    key = hashlib.pbkdf2_hmac(HASH_ALGO, password.encode("utf-8"), salt_bytes, ITERATIONS)
    return key.hex(), salt_bytes.hex()


def verify_password(password: str, hash_hex: str, salt_hex: str) -> bool:
    """Verify password against the stored hash and salt."""
    salt_bytes = bytes.fromhex(salt_hex)
    computed_key, _ = hash_password(password, salt=salt_bytes)
    return hashlib.sha256(computed_key.encode()).digest() == hashlib.sha256(hash_hex.encode()).digest()


# ----------------------------------------------------------------------------- OTP & Email Auth
def create_otp(email: str, token_type: str, validity_minutes: int = 15) -> str:
    """Generate and store a secure 6-digit OTP code in auth_tokens table."""
    clean_email = email.strip().lower()
    code = f"{secrets.randbelow(900000) + 100000}"
    now = datetime.now()
    expires = (now + timedelta(minutes=validity_minutes)).isoformat(timespec="seconds")
    created = now.isoformat(timespec="seconds")

    with db._conn() as con:
        con.execute(
            "DELETE FROM auth_tokens WHERE email = ? AND token_type = ?",
            (clean_email, token_type),
        )
        con.execute(
            """
            INSERT INTO auth_tokens (email, token_type, code, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (clean_email, token_type, code, expires, created),
        )
    return code


def verify_otp(email: str, token_type: str, code: str) -> bool:
    """Verify that the provided OTP is valid and unexpired. Consumes on success."""
    clean_email = email.strip().lower()
    clean_code = code.strip()
    now = datetime.now().isoformat(timespec="seconds")

    with db._conn() as con:
        row = con.execute(
            """
            SELECT id FROM auth_tokens
            WHERE email = ? AND token_type = ? AND code = ? AND expires_at > ?
            """,
            (clean_email, token_type, clean_code, now),
        ).fetchone()

        if row:
            con.execute("DELETE FROM auth_tokens WHERE id = ?", (row["id"],))
            return True
    return False


def get_smtp_config() -> dict[str, Any]:
    """Retrieve SMTP configuration from .env or database settings."""
    env_path = Path(__file__).parent / ".env"
    env_vars: dict[str, str] = {}
    if env_path.exists():
        try:
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env_vars[k.strip()] = v.strip().strip("'\"")
        except Exception:
            pass

    settings = db.get_settings(user_id=1)

    def _secret(key: str) -> str:
        try:
            val = st.secrets.get(key, "")
            return str(val).strip() if val is not None else ""
        except Exception:
            return ""

    host = env_vars.get("SMTP_HOST") or os.environ.get("SMTP_HOST") or _secret("SMTP_HOST") or settings.get("smtp_host", "").strip()
    port_str = env_vars.get("SMTP_PORT") or os.environ.get("SMTP_PORT") or _secret("SMTP_PORT") or str(settings.get("smtp_port", 587))
    try:
        port = int(port_str or 587)
    except ValueError:
        port = 587
    user = env_vars.get("SMTP_USER") or os.environ.get("SMTP_USER") or _secret("SMTP_USER") or settings.get("smtp_user", "").strip()
    password = env_vars.get("SMTP_PASS") or os.environ.get("SMTP_PASS") or _secret("SMTP_PASS") or settings.get("smtp_pass", "").strip()
    sender = env_vars.get("SMTP_SENDER") or os.environ.get("SMTP_SENDER") or _secret("SMTP_SENDER") or settings.get("smtp_sender", "").strip() or user
    ssl_val = env_vars.get("SMTP_SSL") or os.environ.get("SMTP_SSL") or _secret("SMTP_SSL") or str(settings.get("smtp_ssl", "false"))
    use_ssl = ssl_val.lower() in ("true", "1", "yes")
    resend_key = env_vars.get("RESEND_API_KEY") or os.environ.get("RESEND_API_KEY") or _secret("RESEND_API_KEY") or settings.get("resend_api_key", "").strip()
    resend_from = env_vars.get("RESEND_FROM") or os.environ.get("RESEND_FROM") or _secret("RESEND_FROM") or "Lumen <onboarding@resend.dev>"

    is_configured = bool(host and user and password)
    return {
        "host": host,
        "port": port,
        "user": user,
        "pass": password,
        "sender": sender,
        "use_ssl": use_ssl,
        "is_configured": is_configured,
        "resend_api_key": resend_key,
        "resend_from": resend_from,
    }


# ----------------------------------------------------------------------------- DNS MX & Email Delivery
WELL_KNOWN_MX: dict[str, list[tuple[int, str]]] = {
    "gmail.com": [(5, "gmail-smtp-in.l.google.com"), (10, "alt1.gmail-smtp-in.l.google.com"), (20, "alt2.gmail-smtp-in.l.google.com")],
    "googlemail.com": [(5, "gmail-smtp-in.l.google.com"), (10, "alt1.gmail-smtp-in.l.google.com")],
    "outlook.com": [(10, "outlook-com.olc.protection.outlook.com")],
    "hotmail.com": [(10, "hotmail-com.olc.protection.outlook.com")],
    "live.com": [(10, "live-com.olc.protection.outlook.com")],
    "msn.com": [(10, "msn-com.olc.protection.outlook.com")],
    "yahoo.com": [(10, "mta5.am0.yahoodns.net"), (10, "mta6.am0.yahoodns.net")],
    "ymail.com": [(10, "mta5.am0.yahoodns.net")],
    "icloud.com": [(10, "mx1.mail.icloud.com"), (10, "mx2.mail.icloud.com")],
    "me.com": [(10, "mx1.mail.icloud.com")],
    "mac.com": [(10, "mx1.mail.icloud.com")],
    "proton.me": [(10, "mail.protonmail.ch"), (20, "mailsec.protonmail.ch")],
    "protonmail.com": [(10, "mail.protonmail.ch")],
}


def get_mx_records(domain: str) -> list[str]:
    """Resolve DNS MX records for a domain, sorted by priority (lowest preference first)."""
    import subprocess
    import re

    clean_dom = domain.strip().lower()
    if clean_dom in WELL_KNOWN_MX:
        return [host for _, host in sorted(WELL_KNOWN_MX[clean_dom], key=lambda x: x[0])]

    # 1. Try dnspython if installed
    try:
        import dns.resolver
        answers = dns.resolver.resolve(clean_dom, "MX")
        sorted_answers = sorted(answers, key=lambda r: r.preference)
        return [str(r.exchange).rstrip(".") for r in sorted_answers]
    except Exception:
        pass

    # 2. Universal OS nslookup tool
    try:
        res = subprocess.run(
            ["nslookup", "-type=MX", clean_dom, "8.8.8.8"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        records: list[tuple[int, str]] = []
        for line in (res.stdout + "\n" + res.stderr).splitlines():
            m = re.search(r"preference\s*=\s*(\d+).*?mail exchanger\s*=\s*([a-zA-Z0-9.-]+)", line, re.I)
            if m:
                records.append((int(m.group(1)), m.group(2).strip().rstrip(".")))
            else:
                m2 = re.search(r"mail exchanger\s*=\s*([a-zA-Z0-9.-]+)", line, re.I)
                if m2:
                    records.append((10, m2.group(1).strip().rstrip(".")))
        if records:
            records.sort(key=lambda x: x[0])
            return [host for _, host in records]
    except Exception:
        pass

    return []


def send_auth_email(to_email: str, subject: str, code: str, purpose: str) -> tuple[bool, str]:
    """Deliver authentication launch code using configured SMTP, DNS MX lookups, or local sandbox.
    
    Operates like GitHub: sends real emails when mail service is configured, and provides
    instant developer/local sandbox fallback so users are never blocked by residential ISP port 25 restrictions.
    """
    clean_email = to_email.strip().lower()
    if not clean_email or "@" not in clean_email:
        return False, "Please enter a valid email address."

    domain = clean_email.split("@", 1)[1].strip()

    # DNS MX lookup to ensure domain actually exists
    mx_hosts = get_mx_records(domain)
    if not mx_hosts and domain not in ("localhost", "local"):
        return False, f"Domain check failed: No mail servers found for domain '{domain}'. Please verify your email spelling."

    # GitHub-style plain text and HTML emails
    body_text = (
        f"Lumen Authentication\n\n"
        f"Here is your launch code for {purpose}:\n"
        f"  {code}\n\n"
        f"This code will expire in 15 minutes.\n\n"
        f"If you did not request this code, you can safely ignore this email.\n\n"
        f"— The Lumen Security Team"
    )
    body_html = f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;max-width:540px;margin:0 auto;padding:32px 24px;background:#0d1117;color:#c9d1d9;border-radius:12px;border:1px solid #30363d;">
      <div style="text-align:center;margin-bottom:24px;">
        <div style="font-size:36px;line-height:1;">✨</div>
        <h2 style="color:#ffffff;font-size:22px;margin:12px 0 4px;font-weight:600;">Verify your email address</h2>
        <p style="color:#8b949e;font-size:14px;margin:0;">Here is your Lumen launch code for <b>{purpose}</b></p>
      </div>
      <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;padding:24px;text-align:center;margin:24px 0;">
        <p style="color:#8b949e;font-size:13px;text-transform:uppercase;letter-spacing:1px;margin:0 0 10px;font-weight:600;">Your 6-digit verification code</p>
        <div style="font-size:36px;font-weight:700;letter-spacing:8px;color:#58a6ff;font-family:ui-monospace,SFMono-Regular,Consolas,monospace;">{code}</div>
      </div>
      <p style="font-size:13px;color:#8b949e;line-height:1.5;">This launch code will expire in <b>15 minutes</b>. Enter it on the verification page to finish setting up your account.</p>
      <hr style="border:none;border-top:1px solid #21262d;margin:24px 0;">
      <p style="font-size:12px;color:#484f58;margin:0;text-align:center;">If you did not request this verification code, you can safely ignore this email.</p>
    </div>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["To"] = clean_email
    msg.attach(MIMEText(body_text, "plain"))
    msg.attach(MIMEText(body_html, "html"))

    # Priority 1: Resend HTTPS Email API (works reliably on cloud hosts with no email password)
    cfg = get_smtp_config()
    if cfg.get("resend_api_key"):
        ok_r, msg_r = _deliver_via_resend(
            cfg["resend_api_key"],
            clean_email,
            subject,
            body_html,
            body_text,
            from_addr=cfg.get("resend_from") or "Lumen <onboarding@resend.dev>",
        )
        if ok_r:
            return True, f"Verification launch code delivered to {clean_email}! Check your inbox."
        return False, msg_r

    # Priority 2: Configured SMTP credentials (in settings or .env)
    if cfg["is_configured"]:
        sender = cfg["sender"] or cfg["user"]
        msg["From"] = f"Lumen Security <{sender}>"
        try:
            if cfg["use_ssl"] or cfg["port"] == 465:
                server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=10)
            else:
                server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=10)
                server.starttls()
            server.login(cfg["user"], cfg["pass"])
            server.sendmail(sender, [clean_email], msg.as_string())
            server.quit()
            return True, f"Verification launch code delivered to {clean_email}! Check your inbox."
        except Exception as e:
            print(f"[AUTH] Configured SMTP delivery failed: {e}")

    # Priority 3: Zero-config HTTPS Email Delivery (FormSubmit — no password, port, or SMTP host needed)
    fs_status, fs_msg = _deliver_via_formsubmit(clean_email, subject, code, purpose)
    if fs_status == "sent":
        return True, fs_msg
    if fs_status == "activation":
        return False, fs_msg

    # Priority 4: Direct DNS MX Record Lookup delivery (Fast check if port 25 is open)
    sender = "noreply@lumen.finance"
    msg["From"] = f"Lumen Security <{sender}>"
    if mx_hosts:
        for mx_host in mx_hosts[:1]:
            try:
                server = smtplib.SMTP(mx_host, 25, timeout=1.0)
                server.ehlo("lumen.finance")
                if server.has_extn("STARTTLS"):
                    server.starttls()
                    server.ehlo("lumen.finance")
                code_m, _ = server.mail(sender)
                if code_m >= 400:
                    server.quit()
                    continue
                code_r, _ = server.rcpt(clean_email)
                if code_r >= 400:
                    server.quit()
                    continue
                code_d, _ = server.data(msg.as_string())
                server.quit()
                if code_d < 400:
                    return True, f"Verification launch code delivered to {clean_email} via mail server! Check your inbox."
            except Exception:
                continue

    # Mandatory real email delivery: never bypass with an on-screen code
    return False, fs_msg or f"Could not deliver verification email to {clean_email}. Please check your email address and try again."


def _deliver_via_formsubmit(
    to_email: str, subject: str, code: str, purpose: str
) -> tuple[str, str]:
    """Send a real email over HTTPS using FormSubmit with ONLY an email address.

    No password, no port, no SMTP server host, and no API key required.
    Returns (status, message) where status is 'sent', 'activation', or 'error'.
    """
    clean_email = to_email.strip().lower()
    if not clean_email or "@" not in clean_email or "." not in clean_email.split("@", 1)[1]:
        return "error", "Please enter a valid email address."

    domain = clean_email.split("@", 1)[1].strip()
    mx_hosts = get_mx_records(domain)
    if not mx_hosts and domain not in ("localhost", "local"):
        return "error", f"'{domain}' does not appear to be a real email domain. Check your spelling."

    url = f"https://formsubmit.co/ajax/{urllib.parse.quote(clean_email)}"
    payload = json.dumps(
        {
            "_subject": subject,
            "_captcha": "false",
            "_template": "box",
            "App": "Lumen Personal Expense Tracker",
            "Purpose": purpose,
            "Verification Code": code,
            "Message": f"Your 6-digit Lumen verification code is {code}. Enter it in Lumen to verify your email. Expires in 15 minutes.",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://lumen-expense-tracker.streamlit.app",
            "Referer": "https://lumen-expense-tracker.streamlit.app/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        },
        method="POST",
    )
    last_err = "Email service could not send right now. Please try again."
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw) if raw.strip().startswith("{") else {}
                success_val = str(data.get("success", "")).lower()
                msg_text = str(data.get("message", "")).strip()
                if success_val == "true":
                    return "sent", f"Verification code sent to {clean_email}! Check your inbox (and spam folder)."
                if "activat" in msg_text.lower() or "confirm" in msg_text.lower():
                    return (
                        "activation",
                        f"One-time activation email sent to {clean_email}! Open your inbox, click 'Activate Form', then click 'Send Verification Code' again to receive your 6-digit code.",
                    )
                last_err = msg_text or last_err
                break
        except urllib.error.HTTPError as e:
            raw = ""
            try:
                raw = e.read().decode("utf-8", errors="replace")
                data = json.loads(raw) if raw.strip().startswith("{") else {}
                msg_text = str(data.get("message", "")).strip()
                if "activat" in msg_text.lower() or "confirm" in msg_text.lower():
                    return (
                        "activation",
                        f"One-time activation email sent to {clean_email}! Open your inbox, click 'Activate Form', then click 'Send Verification Code' again to receive your 6-digit code.",
                    )
            except Exception:
                msg_text = ""

            if e.code in (502, 503, 504, 521, 522, 524):
                if attempt == 0:
                    time.sleep(1.2)
                    continue
                return (
                    "error",
                    f"The free public email relay (formsubmit.co) is temporarily down (Error {e.code}). "
                    "Please try again in a minute, or add `RESEND_API_KEY = \"re_...\"` to Streamlit Cloud → Settings → Secrets for 100% reliable instant email delivery.",
                )
            return "error", msg_text or f"Email service error ({e.code})."
        except Exception as e:
            if attempt == 0:
                time.sleep(1.0)
                continue
            return "error", f"Could not reach email service: {e}"
    return "error", last_err


def _deliver_via_resend(
    api_key: str,
    to_email: str,
    subject: str,
    html_body: str,
    text_body: str,
    from_addr: str = "Lumen <onboarding@resend.dev>",
) -> tuple[bool, str]:
    """Send an email over HTTPS using Resend API (no SMTP ports or email passwords needed)."""
    payload = json.dumps(
        {
            "from": from_addr,
            "to": [to_email],
            "subject": subject,
            "html": html_body,
            "text": text_body,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Content-Type": "application/json",
            "User-Agent": "Lumen-Expense-Tracker/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            if 200 <= resp.status < 300:
                return True, f"Verification code sent to {to_email}! Check your inbox."
            return False, f"Email API returned status {resp.status}."
    except urllib.error.HTTPError as e:
        try:
            err_body = json.loads(e.read().decode("utf-8", errors="replace"))
            err_msg = err_body.get("message") or err_body.get("error") or str(e)
        except Exception:
            err_msg = str(e)
        return False, f"Resend rejected the request: {err_msg}"
    except Exception as e:
        return False, f"Could not reach Resend API: {e}"


def send_resend_verification_code(api_key: str, to_email: str, code: str) -> tuple[bool, str]:
    """Send a live 6-digit verification code via Resend API to test that the email is real."""
    clean_key = api_key.strip()
    clean_email = to_email.strip().lower()
    if not clean_key:
        return False, "Please paste your Resend API key (starts with re_)."
    if not clean_email or "@" not in clean_email or "." not in clean_email.split("@", 1)[1]:
        return False, "Please enter a valid email address."

    body_text = (
        f"Lumen Email Connection Test\n\n"
        f"Your 6-digit verification code is:\n"
        f"  {code}\n\n"
        f"Enter this code in Lumen to confirm your email is real and finish connecting.\n"
        f"This code expires in 10 minutes.\n\n— Lumen"
    )
    body_html = f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;max-width:520px;margin:0 auto;padding:28px 24px;background:#0d1117;color:#c9d1d9;border-radius:12px;border:1px solid #30363d;">
      <div style="text-align:center;margin-bottom:20px;">
        <div style="font-size:32px;line-height:1;">✨</div>
        <h2 style="color:#ffffff;font-size:20px;margin:10px 0 4px;font-weight:600;">Confirm your email connection</h2>
        <p style="color:#8b949e;font-size:14px;margin:0;">Enter this 6-digit code in Lumen to verify your email is real.</p>
      </div>
      <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;padding:22px;text-align:center;margin:20px 0;">
        <div style="font-size:34px;font-weight:700;letter-spacing:8px;color:#58a6ff;font-family:ui-monospace,SFMono-Regular,Consolas,monospace;">{code}</div>
      </div>
      <p style="font-size:12px;color:#8b949e;text-align:center;margin:0;">Expires in 10 minutes.</p>
    </div>
    """
    return _deliver_via_resend(
        clean_key, clean_email, "[Lumen] Your email verification test code", body_html, body_text
    )


def send_smtp_verification_code(
    host: str, port: int, email: str, password: str, code: str
) -> tuple[bool, str]:
    """Send a real 6-digit verification code directly through the provided SMTP server.

    Does NOT fall back to the local sandbox — used to verify that the email address
    is real and the SMTP credentials actually work before saving them.
    """
    clean_host = host.strip()
    clean_email = email.strip().lower()
    clean_pass = password.strip()

    if not clean_host:
        return False, "Please enter an SMTP server host (e.g. smtp.gmail.com)."
    if not clean_email or "@" not in clean_email or "." not in clean_email.split("@", 1)[1]:
        return False, "Please enter a valid email address."
    if not clean_pass:
        return False, "Please enter your password."

    domain = clean_email.split("@", 1)[1].strip()
    mx_hosts = get_mx_records(domain)
    if not mx_hosts and domain not in ("localhost", "local"):
        return False, f"Email domain '{domain}' does not appear to have a valid mail server."

    body_text = (
        f"Lumen Email Connection Test\n\n"
        f"Your 6-digit verification code is:\n"
        f"  {code}\n\n"
        f"Enter this code in Lumen to confirm your email is real and finish connecting.\n"
        f"This code expires in 10 minutes.\n\n"
        f"— Lumen"
    )
    body_html = f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;max-width:520px;margin:0 auto;padding:28px 24px;background:#0d1117;color:#c9d1d9;border-radius:12px;border:1px solid #30363d;">
      <div style="text-align:center;margin-bottom:20px;">
        <div style="font-size:32px;line-height:1;">✨</div>
        <h2 style="color:#ffffff;font-size:20px;margin:10px 0 4px;font-weight:600;">Confirm your email connection</h2>
        <p style="color:#8b949e;font-size:14px;margin:0;">Enter this 6-digit code in Lumen to verify your email is real.</p>
      </div>
      <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;padding:22px;text-align:center;margin:20px 0;">
        <div style="font-size:34px;font-weight:700;letter-spacing:8px;color:#58a6ff;font-family:ui-monospace,SFMono-Regular,Consolas,monospace;">{code}</div>
      </div>
      <p style="font-size:12px;color:#8b949e;text-align:center;margin:0;">Expires in 10 minutes. If you didn't request this test, you can ignore it.</p>
    </div>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = "[Lumen] Your email verification test code"
    msg["From"] = f"Lumen <{clean_email}>"
    msg["To"] = clean_email
    msg.attach(MIMEText(body_text, "plain"))
    msg.attach(MIMEText(body_html, "html"))

    try:
        if int(port) == 465:
            server = smtplib.SMTP_SSL(clean_host, int(port), timeout=12)
        else:
            server = smtplib.SMTP(clean_host, int(port), timeout=12)
            server.ehlo()
            server.starttls()
            server.ehlo()
        server.login(clean_email, clean_pass)
        server.sendmail(clean_email, [clean_email], msg.as_string())
        server.quit()
        return True, f"Verification code sent to {clean_email}! Check your inbox."
    except smtplib.SMTPAuthenticationError:
        return (
            False,
            "Sign-in was rejected by your email provider. Double-check your email & password "
            "(if you use 2-Step Verification on Gmail/Outlook, generate a sign-in password in your account security settings).",
        )
    except smtplib.SMTPServerDisconnected:
        return (
            False,
            f"The mail server ({clean_host}:{port}) closed the connection during sign-in. "
            "This usually means the provider blocked basic password login (try generating a sign-in password in your account security settings) "
            "or try switching the port between 587 and 465.",
        )
    except (socket.gaierror, TimeoutError, OSError) as e:
        return False, f"Could not reach {clean_host}:{port} ({e}). Check the server host and port."
    except Exception as e:
        return False, f"Could not send test email: {e}"


def request_password_reset(username_or_email: str) -> tuple[bool, str, str | None]:
    """Initiate password reset for a username or email. Returns (success, msg, email)."""
    identifier = username_or_email.strip().lower()
    if not identifier:
        return False, "Please provide your username or email.", None

    with db._conn() as con:
        row = con.execute(
            "SELECT email, username FROM users WHERE username = ? OR email = ?",
            (identifier, identifier),
        ).fetchone()

    if not row:
        return False, "No account found with that username or email.", None

    email = row["email"]
    code = create_otp(email, "reset_password", validity_minutes=15)
    ok, info = send_auth_email(
        email, "[Lumen] Please reset your password", code, "Password Reset"
    )
    if ok:
        return True, info, email
    return False, info, None


def reset_password_with_otp(email: str, code: str, new_password: str) -> tuple[bool, str]:
    """Verify reset OTP and set new password."""
    if len(new_password) < 6:
        return False, "New password must be at least 6 characters."

    clean_email = email.strip().lower()
    if not verify_otp(clean_email, "reset_password", code):
        return False, "Invalid or expired reset code. Please try again."

    new_hash, new_salt = hash_password(new_password)
    with db._conn() as con:
        con.execute(
            "UPDATE users SET password_hash = ?, salt = ? WHERE email = ?",
            (new_hash, new_salt, clean_email),
        )
    return True, "Password reset successfully! You can now sign in."


def request_email_login_otp(email: str) -> tuple[bool, str]:
    """Send one-time passwordless login code to user's registered email."""
    clean_email = email.strip().lower()
    if not clean_email or "@" not in clean_email:
        return False, "Please enter a valid email address."

    with db._conn() as con:
        user = con.execute("SELECT id FROM users WHERE email = ?", (clean_email,)).fetchone()
    if not user:
        return False, "No account found with this email. Please create an account first."

    code = create_otp(clean_email, "email_login", validity_minutes=15)
    ok, msg = send_auth_email(
        clean_email, "[Lumen] Your sign-in launch code", code, "Passwordless Sign-in"
    )
    return ok, msg


def login_with_email_otp(email: str, code: str) -> tuple[bool, str, dict[str, Any] | None]:
    """Authenticate user using email and OTP code."""
    clean_email = email.strip().lower()
    if not verify_otp(clean_email, "email_login", code):
        return False, "Invalid or expired login code.", None

    with db._conn() as con:
        row = con.execute(
            """
            SELECT id, username, email, full_name, avatar, created_at
            FROM users WHERE email = ?
            """,
            (clean_email,),
        ).fetchone()

    if not row:
        return False, "Account could not be found.", None

    user = {
        "id": row["id"],
        "username": row["username"],
        "email": row["email"],
        "full_name": row["full_name"] or row["username"].title(),
        "avatar": row["avatar"] or "👤",
        "created_at": row["created_at"],
    }
    return True, f"Welcome back, {user['full_name']}!", user


# ----------------------------------------------------------------------------- User Management
def register_user(
    username: str,
    email: str,
    password: str,
    full_name: str = "",
    avatar: str = "👤",
) -> tuple[bool, str, dict[str, Any] | None]:
    """Register a new user. Returns (success, message, user_dict)."""
    username = username.strip().lower()
    email = email.strip().lower()

    if not username or len(username) < 3:
        return False, "Username must be at least 3 characters.", None
    if not email or "@" not in email:
        return False, "Please enter a valid email address.", None
    if not password or len(password) < 6:
        return False, "Password must be at least 6 characters.", None

    pwd_hash, salt = hash_password(password)
    now = datetime.now().isoformat(timespec="seconds")

    try:
        with db._conn() as con:
            cur = con.cursor()
            cur.execute(
                """
                INSERT INTO users (username, email, password_hash, salt, full_name, avatar, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (username, email, pwd_hash, salt, full_name.strip() or username.title(), avatar or "👤", now),
            )
            user_id = cur.lastrowid

            # Seed default categories for this user
            for cat, t_type, emoji, color in db.DEFAULT_CATEGORIES:
                con.execute(
                    """
                    INSERT OR IGNORE INTO categories (name, type, emoji, color, user_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (cat, t_type, emoji, color, user_id),
                )

            # Seed default settings
            for k, v in db.DEFAULT_SETTINGS.items():
                val = username.title() if k == "user_name" else v
                con.execute(
                    """
                    INSERT OR IGNORE INTO settings (key, value, user_id)
                    VALUES (?, ?, ?)
                    """,
                    (k, val, user_id),
                )

        user = get_user_by_id(user_id)
        return True, "Account created successfully!", user
    except sqlite3.IntegrityError as e:
        msg = str(e).lower()
        if "username" in msg:
            return False, "Username is already taken. Please pick another.", None
        if "email" in msg:
            return False, "Email is already registered. Please sign in.", None
        return False, "An account with these details already exists.", None


def authenticate_user(username_or_email: str, password: str) -> tuple[bool, str, dict[str, Any] | None]:
    """Authenticate via username or email. Returns (success, message, user_dict)."""
    identifier = username_or_email.strip().lower()
    if not identifier or not password:
        return False, "Please fill in all fields.", None

    with db._conn() as con:
        row = con.execute(
            """
            SELECT id, username, email, password_hash, salt, full_name, avatar, created_at
            FROM users
            WHERE username = ? OR email = ?
            """,
            (identifier, identifier),
        ).fetchone()

    if not row:
        return False, "Invalid username or password.", None

    if not verify_password(password, row["password_hash"], row["salt"]):
        return False, "Invalid username or password.", None

    user = {
        "id": row["id"],
        "username": row["username"],
        "email": row["email"],
        "full_name": row["full_name"] or row["username"].title(),
        "avatar": row["avatar"] or "👤",
        "created_at": row["created_at"],
    }
    return True, f"Welcome back, {user['full_name']}!", user


def get_user_by_id(user_id: int) -> dict[str, Any] | None:
    """Fetch user dict by primary key ID."""
    with db._conn() as con:
        row = con.execute(
            """
            SELECT id, username, email, full_name, avatar, created_at
            FROM users
            WHERE id = ?
            """,
            (int(user_id),),
        ).fetchone()
    if not row:
        return None
    return {
        "id": row["id"],
        "username": row["username"],
        "email": row["email"],
        "full_name": row["full_name"] or row["username"].title(),
        "avatar": row["avatar"] or "👤",
        "created_at": row["created_at"],
    }


def update_profile(user_id: int, full_name: str, avatar: str) -> None:
    """Update profile name and avatar."""
    with db._conn() as con:
        con.execute(
            "UPDATE users SET full_name = ?, avatar = ? WHERE id = ?",
            (full_name.strip(), avatar.strip() or "👤", int(user_id)),
        )


def change_password(user_id: int, old_password: str, new_password: str) -> tuple[bool, str]:
    """Change user password after verifying the old password."""
    if len(new_password) < 6:
        return False, "New password must be at least 6 characters."

    with db._conn() as con:
        row = con.execute(
            "SELECT password_hash, salt FROM users WHERE id = ?", (int(user_id),)
        ).fetchone()

    if not row or not verify_password(old_password, row["password_hash"], row["salt"]):
        return False, "Current password is incorrect."

    new_hash, new_salt = hash_password(new_password)
    with db._conn() as con:
        con.execute(
            "UPDATE users SET password_hash = ?, salt = ? WHERE id = ?",
            (new_hash, new_salt, int(user_id)),
        )
    return True, "Password updated successfully!"


def delete_user_by_id(user_id: int) -> bool:
    """Safely delete a user account and all associated user data (cascade). Protects demo (id=1)."""
    uid = int(user_id)
    if uid == 1:
        return False
    with db._conn() as con:
        user_row = con.execute("SELECT id, email FROM users WHERE id = ?", (uid,)).fetchone()
        if not user_row:
            return False
        clean_e = user_row["email"]
        for tbl in ["transactions", "categories", "budgets", "recurring", "goals", "settings"]:
            try:
                con.execute(f"DELETE FROM {tbl} WHERE user_id = ?", (uid,))
            except Exception:
                pass
        try:
            con.execute("DELETE FROM auth_tokens WHERE email = ?", (clean_e,))
        except Exception:
            pass
        con.execute("DELETE FROM users WHERE id = ?", (uid,))
        return True


def delete_user_by_email(email: str) -> bool:
    """Safely delete a user account by email address (cascade). Protects demo (id=1)."""
    clean_e = email.strip().lower()
    with db._conn() as con:
        user_row = con.execute("SELECT id FROM users WHERE email = ?", (clean_e,)).fetchone()
        if not user_row or int(user_row["id"]) == 1:
            return False
        return delete_user_by_id(int(user_row["id"]))


def get_current_user() -> dict[str, Any] | None:
    """Retrieve the current user from st.session_state if present."""
    return st.session_state.get("user")


def sign_in(user: dict[str, Any]) -> None:
    """Store user in session state, apply any login-page theme choice, and reload."""
    chosen = st.session_state.get("auth_theme")
    if chosen and user and "id" in user:
        try:
            db.set_setting("theme", chosen, user_id=int(user["id"]))
        except Exception:
            pass
    st.session_state["user"] = user
    st.rerun()


def sign_out() -> None:
    """Clear session and sign out."""
    for key in list(st.session_state.keys()):
        del st.session_state[key]
    st.rerun()


def _build_auth_css(theme_name: str) -> tuple[str, dict[str, str]]:
    """Build Mint-structured login CSS adapted to any Lumen theme (default: Mint)."""
    from themes import THEMES, hex_to_rgba

    if theme_name == "Mint" or theme_name not in THEMES:
        p = {
            "name": "Mint",
            "is_dark": False,
            "page_bg": "#F4F5F8",
            "card_bg": "#FFFFFF",
            "card_border": "#E5E7EB",
            "text": "#1A1A1A",
            "title_color": "#1A1A1A",
            "muted": "#4A5568",
            "sub_muted": "#6B7280",
            "primary": "#00A651",
            "primary_hover": "#008F45",
            "primary_active": "#007A3B",
            "primary_btn_bg": "#00A651",
            "primary_text": "#FFFFFF",
            "link": "#00823F",
            "input_bg": "#FFFFFF",
            "input_border": "#D1D5DB",
            "placeholder": "#9CA3AF",
            "sec_bg": "#FFFFFF",
            "sec_hover": "#F9FAFB",
            "sec_border": "#D1D5DB",
            "shadow": "0 2px 8px rgba(0, 0, 0, 0.06)",
            "focus_ring": "rgba(0, 166, 81, 0.14)",
            "err_bg": "#FEF2F2", "err_fg": "#B91C1C", "err_bd": "#FECACA",
            "info_bg": "#EFF6FF", "info_fg": "#1E40AF", "info_bd": "#BFDBFE",
            "ok_bg": "#ECFDF5", "ok_fg": "#065F46", "ok_bd": "#A7F3D0",
        }
    else:
        t = THEMES[theme_name]
        is_dark = t["base"] == "dark"
        primary = t["primary"]
        accent = t["accent"]
        blobs = t.get("blobs", [primary, accent, t.get("accent2", primary)])
        bg_glow = (
            f"radial-gradient(circle at 14% 18%, {hex_to_rgba(blobs[0], 0.22)}, transparent 44%), "
            f"radial-gradient(circle at 88% 22%, {hex_to_rgba(blobs[1], 0.20)}, transparent 46%), "
            f"radial-gradient(circle at 65% 88%, {hex_to_rgba(blobs[2], 0.16)}, transparent 48%), "
            f"{t['bg']}"
        ) if is_dark else (
            f"radial-gradient(circle at 14% 18%, {hex_to_rgba(blobs[0], 0.22)}, transparent 45%), "
            f"radial-gradient(circle at 86% 24%, {hex_to_rgba(blobs[1], 0.18)}, transparent 45%), "
            f"{t['bg']}"
        )
        p = {
            "name": theme_name,
            "is_dark": is_dark,
            "page_bg": bg_glow,
            "card_bg": t["surface"] if is_dark else "rgba(255, 255, 255, 0.88)",
            "card_border": t["border"] if is_dark else "#E5E7EB",
            "text": t["text"] if is_dark else "#1A1A1A",
            "title_color": primary if is_dark else "#1A1A1A",
            "muted": t["muted"] if is_dark else "#4A5568",
            "sub_muted": t["muted"] if is_dark else "#6B7280",
            "primary": primary,
            "primary_hover": accent,
            "primary_active": primary,
            "primary_btn_bg": f"linear-gradient(90deg, {primary}, {accent})" if is_dark else primary,
            "primary_text": "#1A0B16" if is_dark and primary in ("#FF8A5B", "#34D399", "#38BDF8") else "#FFFFFF",
            "link": primary,
            "input_bg": hex_to_rgba(t["bg"], 0.62) if is_dark else "#FFFFFF",
            "input_border": hex_to_rgba(primary, 0.26) if is_dark else "#D1D5DB",
            "placeholder": t["muted"] if is_dark else "#9CA3AF",
            "sec_bg": hex_to_rgba(t["bg2"], 0.72) if is_dark else "#FFFFFF",
            "sec_hover": t["bg2"] if is_dark else "#F9FAFB",
            "sec_border": hex_to_rgba(primary, 0.28) if is_dark else "#D1D5DB",
            "shadow": "0 12px 36px rgba(0, 0, 0, 0.34)" if is_dark else "0 2px 8px rgba(0, 0, 0, 0.06)",
            "focus_ring": hex_to_rgba(primary, 0.22),
            "err_bg": "rgba(239,68,68,0.14)" if is_dark else "#FEF2F2",
            "err_fg": "#FCA5A5" if is_dark else "#B91C1C",
            "err_bd": "rgba(239,68,68,0.35)" if is_dark else "#FECACA",
            "info_bg": hex_to_rgba(primary, 0.12) if is_dark else "#EFF6FF",
            "info_fg": t["text"] if is_dark else "#1E40AF",
            "info_bd": hex_to_rgba(primary, 0.30) if is_dark else "#BFDBFE",
            "ok_bg": "rgba(16,185,129,0.14)" if is_dark else "#ECFDF5",
            "ok_fg": "#6EE7B7" if is_dark else "#065F46",
            "ok_bd": "rgba(16,185,129,0.35)" if is_dark else "#A7F3D0",
        }

    css = f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');

/* Hide Streamlit top toolbar, Share/GitHub icons, hamburger menu, sidebar & collapsed arrow */
header[data-testid="stHeader"],
[data-testid="stToolbar"],
[data-testid="stToolbarActions"],
[data-testid="stAppDeployButton"],
[data-testid="stDecoration"],
[data-testid="stStatusWidget"],
[data-testid="stSidebar"],
[data-testid="stSidebarNav"],
[data-testid="stSidebarCollapsedControl"],
[data-testid="collapsedControl"],
#MainMenu,
footer {{
    display: none !important;
    visibility: hidden !important;
}}

/* Page canvas */
html, body, .stApp,
[data-testid="stAppViewContainer"],
[data-testid="stMain"],
section.main {{
    background: {p["page_bg"]} !important;
    color: {p["text"]} !important;
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif !important;
}}

/* Centered column proportions */
[data-testid="stMainBlockContainer"],
.block-container {{
    max-width: 448px !important;
    padding-top: 2.8rem !important;
    padding-bottom: 3rem !important;
    padding-left: 1rem !important;
    padding-right: 1rem !important;
    margin: 0 auto !important;
}}

/* Centered login card (OG glassmorphic feel on dark themes, crisp white on light themes) */
[data-testid="stForm"] {{
    background: {p["card_bg"]} !important;
    backdrop-filter: blur(14px) !important;
    -webkit-backdrop-filter: blur(14px) !important;
    border: 1px solid {p["card_border"]} !important;
    border-radius: 14px !important;
    padding: 32px !important;
    box-shadow: {p["shadow"]} !important;
}}

/* Headings & labels (never pure #000000) */
.stApp h1, .stApp h2, .stApp h3, .stApp label,
[data-testid="stWidgetLabel"] p {{
    color: {p["text"]} !important;
}}

[data-testid="stWidgetLabel"] {{
    margin-bottom: 4px !important;
}}

[data-testid="stWidgetLabel"] p {{
    font-size: 0.875rem !important;
    font-weight: 500 !important;
    letter-spacing: -0.005em !important;
}}

.stApp p, .stApp h1, .stApp h2, .stApp h3, .stApp label, .stApp input, .stApp button {{
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif !important;
}}

/* Preserve Streamlit Material Symbols icons (expander chevrons, password toggle, etc.) */
[data-testid="stIconMaterial"],
.material-symbols-rounded,
span[translate="no"] {{
    font-family: 'Material Symbols Rounded' !important;
}}

/* Clean text inputs & selectboxes */
[data-testid="stTextInput"] input,
[data-testid="stTextInput"] > div > div {{
    background-color: {p["input_bg"]} !important;
    color: {p["text"]} !important;
    border-radius: 8px !important;
}}

[data-testid="stTextInput"] [data-baseweb="input"],
[data-testid="stSelectbox"] [data-baseweb="select"] > div {{
    background-color: {p["input_bg"]} !important;
    border: 1px solid {p["input_border"]} !important;
    border-radius: 8px !important;
    min-height: 44px !important;
    box-shadow: none !important;
    color: {p["text"]} !important;
    transition: border-color 0.15s ease, box-shadow 0.15s ease !important;
}}

[data-testid="stSelectbox"] [data-baseweb="select"] span,
[data-testid="stSelectbox"] [data-baseweb="select"] svg {{
    color: {p["text"]} !important;
    fill: {p["muted"]} !important;
}}

[data-testid="stTextInput"] [data-baseweb="input"]:focus-within {{
    border-color: {p["primary"]} !important;
    box-shadow: 0 0 0 3px {p["focus_ring"]} !important;
}}

[data-testid="stTextInput"] input::placeholder {{
    color: {p["placeholder"]} !important;
}}

[data-testid="stTextInput"] button {{
    color: {p["muted"]} !important;
    background: transparent !important;
}}

/* Primary Sign In / submit button */
[data-testid="stFormSubmitButton"] button,
button[kind="primary"],
button[data-testid="stBaseButton-primary"],
button[data-testid="stBaseButton-primaryFormSubmit"] {{
    background: {p["primary_btn_bg"]} !important;
    color: {p["primary_text"]} !important;
    border: none !important;
    border-radius: 9px !important;
    font-weight: 600 !important;
    font-size: 0.95rem !important;
    min-height: 44px !important;
    box-shadow: none !important;
    transition: opacity 0.15s ease, transform 0.15s ease !important;
}}

[data-testid="stFormSubmitButton"] button p,
button[kind="primary"] p,
button[data-testid="stBaseButton-primary"] p,
button[data-testid="stBaseButton-primaryFormSubmit"] p {{
    color: {p["primary_text"]} !important;
    font-weight: 600 !important;
}}

[data-testid="stFormSubmitButton"] button:hover,
button[kind="primary"]:hover,
button[data-testid="stBaseButton-primary"]:hover,
button[data-testid="stBaseButton-primaryFormSubmit"]:hover {{
    background: {p["primary_hover"]} !important;
    background-color: {p["primary_hover"]} !important;
    color: {p["primary_text"]} !important;
}}

[data-testid="stFormSubmitButton"] button:active,
button[kind="primary"]:active {{
    background: {p["primary_active"]} !important;
    background-color: {p["primary_active"]} !important;
}}

/* Secondary buttons */
button[kind="secondary"],
button[data-testid="stBaseButton-secondary"] {{
    background: {p["sec_bg"]} !important;
    background-image: none !important;
    color: {p["text"]} !important;
    border: 1px solid {p["sec_border"]} !important;
    border-radius: 8px !important;
    font-weight: 500 !important;
    font-size: 0.9rem !important;
    min-height: 42px !important;
    box-shadow: none !important;
}}

button[kind="secondary"] p,
button[data-testid="stBaseButton-secondary"] p {{
    color: {p["text"]} !important;
}}

button[kind="secondary"]:hover,
button[data-testid="stBaseButton-secondary"]:hover {{
    background: {p["sec_hover"]} !important;
    border-color: {p["primary"]} !important;
}}

/* Plain text link buttons (tertiary) */
button[kind="tertiary"],
button[data-testid="stBaseButton-tertiary"] {{
    background: transparent !important;
    background-image: none !important;
    border: none !important;
    box-shadow: none !important;
    padding: 4px 6px !important;
    min-height: 0 !important;
    color: {p["link"]} !important;
}}

button[kind="tertiary"] p,
button[data-testid="stBaseButton-tertiary"] p {{
    color: {p["link"]} !important;
    font-size: 0.875rem !important;
    font-weight: 500 !important;
}}

button[kind="tertiary"]:hover p,
button[data-testid="stBaseButton-tertiary"]:hover p {{
    color: {p["primary"]} !important;
    text-decoration: underline !important;
}}

/* Expander styling */
[data-testid="stExpander"] {{
    background: {p["card_bg"]} !important;
    border: 1px solid {p["card_border"]} !important;
    border-radius: 10px !important;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.04) !important;
}}

[data-testid="stExpander"] summary,
[data-testid="stExpander"] summary p {{
    color: {p["text"]} !important;
    font-weight: 500 !important;
    font-size: 0.88rem !important;
}}

[data-testid="stExpander"] summary [data-testid="stIconMaterial"],
[data-testid="stExpander"] summary svg {{
    fill: {p["muted"]} !important;
    color: {p["muted"]} !important;
}}

/* Alerts & inline validation */
[data-testid="stAlert"] {{
    border-radius: 8px !important;
    font-size: 0.875rem !important;
}}

.lm-inline-err {{
    color: {p["err_fg"]};
    background: {p["err_bg"]};
    border: 1px solid {p["err_bd"]};
    border-radius: 8px;
    padding: 10px 12px;
    font-size: 0.86rem;
    line-height: 1.4;
    margin-bottom: 12px;
}}

.lm-inline-info {{
    color: {p["info_fg"]};
    background: {p["info_bg"]};
    border: 1px solid {p["info_bd"]};
    border-radius: 8px;
    padding: 10px 12px;
    font-size: 0.86rem;
    line-height: 1.45;
    margin-bottom: 12px;
}}

.lm-inline-ok {{
    color: {p["ok_fg"]};
    background: {p["ok_bg"]};
    border: 1px solid {p["ok_bd"]};
    border-radius: 8px;
    padding: 10px 12px;
    font-size: 0.86rem;
    line-height: 1.45;
    margin-bottom: 12px;
}}

.lm-auth-card-info {{
    background: {p["card_bg"]};
    border: 1px solid {p["card_border"]};
    border-radius: 12px;
    padding: 20px 24px;
    box-shadow: {p["shadow"]};
    margin-bottom: 14px;
}}

.lm-auth-divider {{
    display: flex;
    align-items: center;
    gap: 12px;
    margin: 18px 0 14px;
    color: {p["muted"]};
    font-size: 0.82rem;
}}

.lm-auth-divider::before,
.lm-auth-divider::after {{
    content: "";
    flex: 1;
    height: 1px;
    background: {p["card_border"]};
}}

/* Mint-style checkbox */
[data-testid="stCheckbox"] label p {{
    color: {p["muted"]} !important;
    font-size: 0.86rem !important;
    font-weight: 400 !important;
}}

[data-testid="stCheckbox"] input:checked + div {{
    background-color: {p["primary"]} !important;
    border-color: {p["primary"]} !important;
}}

.lm-mint-legal {{
    margin: 14px 0 0;
    text-align: center;
    font-size: 0.75rem;
    color: {p["sub_muted"]};
    line-height: 1.5;
}}

.lm-mint-legal span {{
    color: {p["link"]};
    font-weight: 500;
}}

.lm-mint-footer {{
    text-align: center;
    margin-top: 22px;
    padding-top: 16px;
    border-top: 1px solid {p["card_border"]};
    font-size: 0.76rem;
    color: {p["sub_muted"]};
    line-height: 1.65;
}}

.lm-mint-footer-links {{
    display: flex;
    justify-content: center;
    gap: 18px;
    margin-bottom: 6px;
    color: {p["muted"]};
    font-weight: 500;
}}

@keyframes lm-const-cycle {{
    0% {{ opacity: 0; transform: scale(0.92); }}
    5%, 22% {{ opacity: 1; transform: scale(1); }}
    27%, 100% {{ opacity: 0; transform: scale(0.92); }}
}}
.lm-const-g {{
    transform-origin: 22px 22px;
    opacity: 0;
    animation: lm-const-cycle 16s ease-in-out infinite;
}}
.lm-const-1 {{ animation-delay: 0s; }}
.lm-const-2 {{ animation-delay: 4s; }}
.lm-const-3 {{ animation-delay: 8s; }}
.lm-const-4 {{ animation-delay: 12s; }}
</style>
"""
    return css, p


def _set_auth_view(view_name: str) -> None:
    st.session_state["auth_view"] = view_name
    st.session_state.pop("login_trouble_email", None)
    st.rerun()


def _render_email_verify_expander(key_prefix: str) -> None:
    """Render the email-only real verification code dropdown (no password, port, or SMTP host)."""
    with st.expander("Verify your email address"):
        st.markdown(
            "<p style='color:#4A5568;font-size:0.85rem;margin:0 0 10px;line-height:1.45;'>"
            "Enter your email address to receive a 6-digit verification code and confirm your inbox can receive messages."
            "</p>",
            unsafe_allow_html=True,
        )
        saved_verified = db.get_settings(user_id=1).get("verified_email", "").strip()
        if saved_verified:
            st.markdown(
                f"<div class='lm-inline-ok'>Verified email: <b>{saved_verified}</b></div>",
                unsafe_allow_html=True,
            )

        only_email_in = st.text_input(
            "Email address",
            value=saved_verified,
            placeholder="name@example.com",
            key=f"{key_prefix}_only_email_input",
        )

        if st.button(
            "Send verification code",
            type="primary",
            key=f"{key_prefix}_send_only_email_code",
            width="stretch",
        ):
            clean_test_email = (only_email_in or "").strip().lower()
            if not clean_test_email:
                st.markdown("<div class='lm-inline-err'>Please enter your email address.</div>", unsafe_allow_html=True)
            elif "@" not in clean_test_email or "." not in clean_test_email.split("@", 1)[-1]:
                st.markdown("<div class='lm-inline-err'>Please enter a valid email address.</div>", unsafe_allow_html=True)
            else:
                with st.spinner(f"Sending verification code to {clean_test_email}..."):
                    test_code = create_otp(clean_test_email, "email_real_test", validity_minutes=15)
                    ok_send, msg_send = send_auth_email(
                        clean_test_email,
                        "[Lumen] Your 6-digit verification code",
                        test_code,
                        "Email Verification",
                    )
                if ok_send:
                    st.session_state["email_verify_pending"] = clean_test_email
                    st.session_state.pop("email_verify_activation_needed", None)
                    st.rerun()
                elif "activat" in msg_send.lower():
                    st.session_state["email_verify_activation_needed"] = clean_test_email
                    st.session_state.pop("email_verify_pending", None)
                    st.rerun()
                else:
                    st.markdown(f"<div class='lm-inline-err'>{msg_send}</div>", unsafe_allow_html=True)

        act_email = st.session_state.get("email_verify_activation_needed")
        if act_email:
            st.markdown(
                f"<div class='lm-inline-info'>One-time activation email sent to <b>{act_email}</b>. "
                "Open your inbox, click <b>Activate Form</b>, then click <b>Send verification code</b> again.</div>",
                unsafe_allow_html=True,
            )

        pending_email = st.session_state.get("email_verify_pending")
        if pending_email:
            st.markdown(
                f"<div class='lm-inline-info'>We sent a 6-digit verification code to <b>{pending_email}</b>. "
                "Enter it below to confirm your email address.</div>",
                unsafe_allow_html=True,
            )
            c_vc, c_vb = st.columns([2, 1.3], vertical_alignment="bottom")
            code_in = c_vc.text_input(
                "Verification code",
                placeholder="123456",
                max_chars=6,
                key=f"{key_prefix}_only_email_verify_code",
            )
            if c_vb.button(
                "Verify",
                type="primary",
                key=f"{key_prefix}_confirm_only_email_code",
                width="stretch",
            ):
                entered = (code_in or "").strip()
                if not entered:
                    st.markdown("<div class='lm-inline-err'>Please enter the 6-digit code from your email.</div>", unsafe_allow_html=True)
                elif verify_otp(pending_email, "email_real_test", entered):
                    db.set_setting("verified_email", pending_email, user_id=1)
                    st.session_state.pop("email_verify_pending", None)
                    st.markdown(
                        f"<div class='lm-inline-ok'><b>{pending_email}</b> is verified and ready for email delivery.</div>",
                        unsafe_allow_html=True,
                    )
                else:
                    st.markdown("<div class='lm-inline-err'>Invalid or expired code. Check your inbox or request a new code.</div>", unsafe_allow_html=True)

            if st.button("Cancel", key=f"{key_prefix}_cancel_only_email_verify", type="tertiary"):
                st.session_state.pop("email_verify_pending", None)
                st.rerun()


# ----------------------------------------------------------------------------- Auth Portal UI
def render_auth_page() -> None:
    """Render the clean, themeable Mint-inspired Sign In, Create Account, Forgot Password, and OTP portal."""
    from themes import THEMES

    theme_order = ["Sunset", "Midnight", "Aurora", "Ocean", "Dream", "Mint", "Light", "Dark"]
    available_themes = [t for t in theme_order if t in THEMES]
    active_theme = st.session_state.get("auth_theme", "Sunset")
    if active_theme not in available_themes:
        active_theme = "Sunset"

    css, p = _build_auth_css(active_theme)
    st.markdown(css, unsafe_allow_html=True)

    t_obj = THEMES.get(active_theme, THEMES["Sunset"])
    star_main = p["primary"]
    star_inner = t_obj.get("accent2", p["primary"])

    # OG-inspired vertical stacked header: cycling constellation emblem above bold Lumen wordmark
    st.markdown(
        f"""
        <div style="text-align:center;margin:0 0 24px;">
          <div style="display:inline-flex;align-items:center;justify-content:center;margin-bottom:8px;">
            <svg width="56" height="56" viewBox="0 0 44 44" fill="none" xmlns="http://www.w3.org/2000/svg" aria-label="Taurus, Big Dipper, Orion, and Hydra constellations">
              <!-- 1: Taurus (The Bull) -->
              <g class="lm-const-g lm-const-1">
                <title>Taurus</title>
                <polyline points="8,3 16,17 17.5,19.5 19,21.5 20,18.5 20.5,16 17,2" stroke="{star_main}" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" opacity="0.6"/>
                <polyline points="20.5,16 27.5,17.5 34,19" stroke="{star_main}" stroke-width="1.35" stroke-linecap="round" opacity="0.6"/>
                <polyline points="19,21.5 21,28.5 27.5,39.5" stroke="{star_main}" stroke-width="1.35" stroke-linecap="round" opacity="0.6"/>
                <circle cx="8" cy="3" r="1.5" fill="{star_main}"/>
                <circle cx="17" cy="2" r="1.4" fill="{star_main}"/>
                <circle cx="16" cy="17" r="2.2" fill="{star_inner}"/>
                <circle cx="17.5" cy="19.5" r="1.3" fill="{star_main}"/>
                <circle cx="19" cy="21.5" r="1.5" fill="{star_main}"/>
                <circle cx="20.5" cy="16" r="1.5" fill="{star_main}"/>
                <circle cx="27.5" cy="17.5" r="1.3" fill="{star_main}"/>
                <circle cx="34" cy="19" r="1.8" fill="{star_inner}"/>
                <circle cx="21" cy="28.5" r="1.4" fill="{star_main}"/>
                <circle cx="27.5" cy="39.5" r="1.5" fill="{star_main}"/>
              </g>
              <!-- 2: Big Dipper (Ursa Major) -->
              <g class="lm-const-g lm-const-2">
                <title>Big Dipper</title>
                <polyline points="4,10 11,13 16,20 20,26 19,34 31,38 35,29 20,26" stroke="{star_main}" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" opacity="0.6"/>
                <line x1="35" y1="29" x2="40" y2="21.5" stroke="{star_main}" stroke-width="1.35" stroke-linecap="round" opacity="0.6"/>
                <circle cx="4" cy="10" r="1.8" fill="{star_main}"/>
                <circle cx="11" cy="13" r="1.7" fill="{star_main}"/>
                <circle cx="16" cy="20" r="1.9" fill="{star_inner}"/>
                <circle cx="20" cy="26" r="1.6" fill="{star_main}"/>
                <circle cx="19" cy="34" r="1.6" fill="{star_main}"/>
                <circle cx="31" cy="38" r="1.8" fill="{star_main}"/>
                <circle cx="35" cy="29" r="2.1" fill="{star_inner}"/>
                <circle cx="40" cy="21.5" r="1.5" fill="{star_main}"/>
              </g>
              <!-- 3: Orion (The Hunter) -->
              <g class="lm-const-g lm-const-3">
                <title>Orion</title>
                <polyline points="5,5 10,15 17,13 21,19 19,26 24,36 11,39 15,28 10,15" stroke="{star_main}" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" opacity="0.6"/>
                <line x1="15" y1="28" x2="19" y2="26" stroke="{star_main}" stroke-width="1.4" stroke-linecap="round" opacity="0.75"/>
                <line x1="21" y1="19" x2="32" y2="19.5" stroke="{star_main}" stroke-width="1.25" stroke-linecap="round" opacity="0.55"/>
                <polyline points="30,12 32,16 32,19.5 29,25.5" stroke="{star_main}" stroke-width="1.25" stroke-linecap="round" stroke-linejoin="round" opacity="0.55"/>
                <circle cx="5" cy="5" r="1.5" fill="{star_main}"/>
                <circle cx="10" cy="15" r="2.3" fill="{star_inner}"/>
                <circle cx="17" cy="13" r="1.5" fill="{star_main}"/>
                <circle cx="21" cy="19" r="1.6" fill="{star_main}"/>
                <circle cx="15" cy="28" r="1.6" fill="{star_main}"/>
                <circle cx="17" cy="27" r="1.6" fill="{star_main}"/>
                <circle cx="19" cy="26" r="1.6" fill="{star_main}"/>
                <circle cx="11" cy="39" r="1.6" fill="{star_main}"/>
                <circle cx="24" cy="36" r="2.2" fill="{star_inner}"/>
                <circle cx="30" cy="12" r="1.3" fill="{star_main}"/>
                <circle cx="32" cy="16" r="1.3" fill="{star_main}"/>
                <circle cx="32" cy="19.5" r="1.5" fill="{star_main}"/>
                <circle cx="29" cy="25.5" r="1.3" fill="{star_main}"/>
              </g>
              <!-- 4: Hydra -->
              <g class="lm-const-g lm-const-4">
                <title>Hydra</title>
                <polyline points="3,34 8,31.5 13,27 21,35 23,33.5 25,25.5 27,20.5 29.5,21.5 31,18.5 33,20.5 36,16.5 34.5,11 37.5,9 39.5,7 41,7 42,8.5 41,10 39.5,9 39.5,7" stroke="{star_main}" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" opacity="0.65"/>
                <circle cx="3" cy="34" r="1.6" fill="{star_main}"/>
                <circle cx="8" cy="31.5" r="1.5" fill="{star_main}"/>
                <circle cx="13" cy="27" r="1.7" fill="{star_main}"/>
                <circle cx="21" cy="35" r="1.6" fill="{star_main}"/>
                <circle cx="23" cy="33.5" r="1.5" fill="{star_main}"/>
                <circle cx="25" cy="25.5" r="2.0" fill="{star_inner}"/>
                <circle cx="27" cy="20.5" r="1.6" fill="{star_main}"/>
                <circle cx="29.5" cy="21.5" r="1.5" fill="{star_main}"/>
                <circle cx="31" cy="18.5" r="1.6" fill="{star_main}"/>
                <circle cx="33" cy="20.5" r="1.5" fill="{star_main}"/>
                <circle cx="36" cy="16.5" r="1.6" fill="{star_main}"/>
                <circle cx="34.5" cy="11" r="1.6" fill="{star_main}"/>
                <circle cx="37.5" cy="9" r="1.5" fill="{star_main}"/>
                <circle cx="39.5" cy="7" r="1.5" fill="{star_inner}"/>
                <circle cx="42" cy="8.5" r="1.5" fill="{star_main}"/>
                <circle cx="41" cy="10" r="1.4" fill="{star_main}"/>
              </g>
            </svg>
          </div>
          <h1 style="margin:0 0 6px;font-size:2.35rem;font-weight:700;letter-spacing:-0.03em;color:{p['title_color']};line-height:1.05;">Lumen</h1>
          <p style="margin:0 auto;font-size:0.94rem;color:{p['muted']};line-height:1.45;max-width:360px;">
            Track your spending and manage your monthly budget in one place.
          </p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    view = st.session_state.get("auth_view", "signin")

    # ------------------------------------------------------------------------- Sign In View
    if view == "signin":
        with st.form("login_form", border=True):
            st.markdown(
                f"<h2 style='margin:0 0 4px;text-align:center;font-size:1.38rem;font-weight:600;color:{p['text']};letter-spacing:-0.015em;'>Sign in to Lumen</h2>"
                f"<p style='margin:0 0 22px;text-align:center;font-size:0.86rem;color:{p['muted']};'>One account for everything in your personal ledger.</p>",
                unsafe_allow_html=True,
            )
            ident = st.text_input("Email address", placeholder="name@example.com")
            pwd = st.text_input("Password", type="password", placeholder="Enter your password")
            st.checkbox("Remember me", value=True, key="login_remember_me")
            err_slot = st.empty()
            submitted = st.form_submit_button("Sign In", type="primary", width="stretch")

            st.markdown(
                "<p class='lm-mint-legal'>"
                "By selecting Sign In, you agree to our <span>Terms</span> and have read and acknowledge our <span>Privacy Statement</span>."
                "</p>",
                unsafe_allow_html=True,
            )

            if submitted:
                clean_ident = (ident or "").strip()
                if not clean_ident:
                    err_slot.markdown(
                        "<div class='lm-inline-err'>Please enter your email address.</div>",
                        unsafe_allow_html=True,
                    )
                elif "@" in clean_ident and "." not in clean_ident.split("@", 1)[-1]:
                    err_slot.markdown(
                        "<div class='lm-inline-err'>Please enter a valid email address.</div>",
                        unsafe_allow_html=True,
                    )
                elif not pwd:
                    err_slot.markdown(
                        "<div class='lm-inline-err'>Please enter your password.</div>",
                        unsafe_allow_html=True,
                    )
                else:
                    ok, msg, user = authenticate_user(clean_ident, pwd)
                    if ok and user:
                        sign_in(user)
                    else:
                        err_slot.markdown(
                            f"<div class='lm-inline-err'>{msg}</div>",
                            unsafe_allow_html=True,
                        )
                        if "@" in clean_ident:
                            st.session_state["login_trouble_email"] = clean_ident.lower()

        trouble_email = st.session_state.get("login_trouble_email")
        if trouble_email:
            st.markdown(
                f"<div class='lm-inline-info'>Having trouble signing in as <b>{trouble_email}</b>? "
                "You can sign in with a one-time code instead.</div>",
                unsafe_allow_html=True,
            )
            col_tr1, col_tr2 = st.columns([2, 1])
            with col_tr1:
                if st.button("Send one-time code", width="stretch", key="btn_trouble_otp"):
                    ok_otp, msg_otp = request_email_login_otp(trouble_email)
                    if ok_otp:
                        st.session_state["otp_target_email"] = trouble_email
                        st.session_state.pop("login_trouble_email", None)
                        _set_auth_view("otp")
                    else:
                        st.markdown(f"<div class='lm-inline-err'>{msg_otp}</div>", unsafe_allow_html=True)
            with col_tr2:
                if st.button("Dismiss", width="stretch", key="btn_trouble_dismiss"):
                    st.session_state.pop("login_trouble_email", None)
                    st.rerun()

        # Plain text links directly underneath the Sign In card
        st.markdown("<div style='height:10px;'></div>", unsafe_allow_html=True)
        l1, l2 = st.columns(2)
        with l1:
            if st.button("Create an account", type="tertiary", key="link_to_signup", width="stretch"):
                _set_auth_view("signup")
        with l2:
            if st.button("Forgot password?", type="tertiary", key="link_to_forgot", width="stretch"):
                _set_auth_view("forgot")

        if st.button("Sign in with a one-time code", type="tertiary", key="link_to_otp", width="stretch"):
            _set_auth_view("otp")

        st.markdown("<div class='lm-auth-divider'>or</div>", unsafe_allow_html=True)

        if st.button("Try demo account", width="stretch", key="btn_demo_login"):
            ok, msg, user = authenticate_user("demo", "demo123")
            if ok and user:
                sign_in(user)
            else:
                st.markdown("<div class='lm-inline-err'>Demo account could not be found.</div>", unsafe_allow_html=True)

        st.markdown("<div style='height:10px;'></div>", unsafe_allow_html=True)
        _render_email_verify_expander("login")

    # ------------------------------------------------------------------------- Create Account View
    elif view == "signup":
        conflict_otp = st.session_state.get("conflict_otp_target")
        conflict = st.session_state.get("signup_conflict")
        verified_target = st.session_state.get("su_email_verified_target")

        if conflict_otp:
            with st.form("conflict_otp_form", border=True):
                st.markdown(
                    "<h2 style='margin:0 0 6px;font-size:1.25rem;font-weight:600;color:#1A1A1A;'>Enter your sign-in code</h2>"
                    f"<p style='margin:0 0 18px;font-size:0.86rem;color:#4A5568;'>We sent a 6-digit code to <b>{conflict_otp}</b>.</p>",
                    unsafe_allow_html=True,
                )
                c_otp_code = st.text_input("Verification code", placeholder="123456", max_chars=6)
                err_slot = st.empty()
                c_otp_sub = st.form_submit_button("Verify and Sign In", type="primary", width="stretch")

                if c_otp_sub:
                    if not (c_otp_code or "").strip():
                        err_slot.markdown("<div class='lm-inline-err'>Please enter the 6-digit code from your email.</div>", unsafe_allow_html=True)
                    else:
                        ok, msg, u = login_with_email_otp(conflict_otp, c_otp_code)
                        if ok and u:
                            st.session_state.pop("conflict_otp_target", None)
                            st.session_state.pop("signup_conflict", None)
                            sign_in(u)
                        else:
                            err_slot.markdown(f"<div class='lm-inline-err'>{msg}</div>", unsafe_allow_html=True)

            if st.button("Back to options", type="tertiary", key="btn_c_otp_back", width="stretch"):
                st.session_state.pop("conflict_otp_target", None)
                st.rerun()

        elif conflict:
            st.markdown(
                f"""
                <div class="lm-auth-card-info">
                  <h3 style="margin:0 0 6px;color:#1A1A1A;font-size:1.15rem;font-weight:600;">Email already registered</h3>
                  <p style="margin:0;font-size:0.88rem;color:#4A5568;line-height:1.5;">
                    <b>{conflict['email']}</b> is already linked to account <b>@{conflict['existing_username']}</b>.
                    Choose how you would like to continue:
                  </p>
                </div>
                """,
                unsafe_allow_html=True,
            )

            c_res1, c_res2 = st.columns(2)
            with c_res1:
                if st.button("Sign in with code", type="primary", width="stretch", key="btn_conflict_instant_login"):
                    with st.spinner("Sending sign-in code to your email..."):
                        code = create_otp(conflict["email"], "email_login", validity_minutes=15)
                        ok_s, msg_s = send_auth_email(conflict["email"], "[Lumen] Sign-in verification code", code, "Sign-In")
                    if ok_s:
                        st.session_state["conflict_otp_target"] = conflict["email"]
                        st.rerun()
                    else:
                        st.markdown(f"<div class='lm-inline-info'>{msg_s}</div>", unsafe_allow_html=True)

            with c_res2:
                if st.button("Replace existing account", width="stretch", key="btn_conflict_overwrite"):
                    if conflict["existing_id"] == 1:
                        st.markdown("<div class='lm-inline-err'>The default demo account cannot be replaced.</div>", unsafe_allow_html=True)
                    else:
                        with st.spinner("Sending verification code..."):
                            code = create_otp(conflict["email"], "signup_verify", validity_minutes=15)
                            ok_s, msg_s = send_auth_email(
                                conflict["email"], "[Lumen] Confirm account replacement", code, "Account Verification"
                            )
                        if ok_s:
                            st.session_state["su_email_verified_target"] = conflict["email"]
                            st.session_state["su_cached_data"] = {
                                "user": conflict["desired_username"],
                                "email": conflict["email"],
                                "name": conflict["desired_name"],
                                "avatar": conflict["desired_avatar"],
                                "pwd": conflict["desired_pwd"],
                                "overwrite_id": conflict["existing_id"],
                            }
                            st.session_state.pop("signup_conflict", None)
                            st.rerun()
                        else:
                            st.markdown(f"<div class='lm-inline-info'>{msg_s}</div>", unsafe_allow_html=True)

            c_res3, c_res4 = st.columns(2)
            with c_res3:
                if st.button("Reset password", width="stretch", key="btn_conflict_reset"):
                    with st.spinner("Sending password reset code..."):
                        code = create_otp(conflict["email"], "reset_password", validity_minutes=15)
                        ok_s, msg_s = send_auth_email(conflict["email"], "[Lumen] Password reset code", code, "Password Reset")
                    if ok_s:
                        st.session_state["fp_target_email"] = conflict["email"]
                        st.session_state.pop("signup_conflict", None)
                        _set_auth_view("forgot")
                    else:
                        st.markdown(f"<div class='lm-inline-info'>{msg_s}</div>", unsafe_allow_html=True)

            with c_res4:
                if st.button("Use another email", width="stretch", key="btn_conflict_cancel"):
                    st.session_state.pop("signup_conflict", None)
                    st.rerun()

        elif not verified_target:
            with st.form("signup_details_form", border=True):
                st.markdown(
                    "<h2 style='margin:0 0 4px;font-size:1.3rem;font-weight:600;color:#1A1A1A;'>Create an account</h2>"
                    "<p style='margin:0 0 18px;font-size:0.86rem;color:#4A5568;'>We will send a 6-digit code to verify your email.</p>",
                    unsafe_allow_html=True,
                )
                su_name = st.text_input("Full name", placeholder="Alex Morgan")
                su_user = st.text_input("Username", placeholder="alex")
                su_email = st.text_input("Email address", placeholder="name@example.com")
                p1, p2 = st.columns(2)
                su_pwd = p1.text_input("Password", type="password", placeholder="At least 6 characters")
                su_cpwd = p2.text_input("Confirm password", type="password", placeholder="Re-enter password")
                err_slot = st.empty()

                send_submitted = st.form_submit_button("Continue", type="primary", width="stretch")

                if send_submitted:
                    clean_e = (su_email or "").strip().lower()
                    clean_u = (su_user or "").strip().lower()
                    if not clean_e:
                        err_slot.markdown("<div class='lm-inline-err'>Please enter your email address.</div>", unsafe_allow_html=True)
                    elif "@" not in clean_e or "." not in clean_e.split("@", 1)[-1]:
                        err_slot.markdown("<div class='lm-inline-err'>Please enter a valid email address.</div>", unsafe_allow_html=True)
                    elif not clean_u or len(clean_u) < 3:
                        err_slot.markdown("<div class='lm-inline-err'>Username must be at least 3 characters.</div>", unsafe_allow_html=True)
                    elif not su_pwd or len(su_pwd) < 6:
                        err_slot.markdown("<div class='lm-inline-err'>Password must be at least 6 characters.</div>", unsafe_allow_html=True)
                    elif su_pwd != su_cpwd:
                        err_slot.markdown("<div class='lm-inline-err'>Passwords do not match.</div>", unsafe_allow_html=True)
                    else:
                        with db._conn() as con:
                            taken_email = con.execute(
                                "SELECT id, username, email, password_hash, salt, full_name, avatar FROM users WHERE email = ?",
                                (clean_e,),
                            ).fetchone()
                            taken_user = con.execute(
                                "SELECT id, username, email FROM users WHERE username = ?",
                                (clean_u,),
                            ).fetchone()

                        if taken_email:
                            if verify_password(su_pwd, taken_email["password_hash"], taken_email["salt"]):
                                user_obj = get_user_by_id(taken_email["id"])
                                sign_in(user_obj)
                            else:
                                st.session_state["signup_conflict"] = {
                                    "existing_id": taken_email["id"],
                                    "existing_username": taken_email["username"],
                                    "email": clean_e,
                                    "desired_username": clean_u,
                                    "desired_name": su_name,
                                    "desired_avatar": "👤",
                                    "desired_pwd": su_pwd,
                                }
                                st.rerun()
                        elif taken_user:
                            err_slot.markdown(
                                f"<div class='lm-inline-err'>Username '{clean_u}' is already taken. Try '{clean_u}_{secrets.randbelow(90) + 10}'.</div>",
                                unsafe_allow_html=True,
                            )
                        else:
                            with st.spinner("Sending verification code..."):
                                code = create_otp(clean_e, "signup_verify", validity_minutes=15)
                                ok, info = send_auth_email(clean_e, "[Lumen] Verify your email address", code, "Account Verification")
                            if ok:
                                st.session_state["su_email_verified_target"] = clean_e
                                st.session_state["su_cached_data"] = {
                                    "user": clean_u,
                                    "email": clean_e,
                                    "name": su_name,
                                    "avatar": "👤",
                                    "pwd": su_pwd,
                                }
                                st.rerun()
                            else:
                                err_slot.markdown(f"<div class='lm-inline-err'>{info}</div>", unsafe_allow_html=True)
        else:
            with st.form("signup_confirm_form", border=True):
                st.markdown(
                    "<h2 style='margin:0 0 6px;font-size:1.25rem;font-weight:600;color:#1A1A1A;'>Verify your email</h2>"
                    f"<p style='margin:0 0 18px;font-size:0.86rem;color:#4A5568;'>Enter the 6-digit code sent to <b>{verified_target}</b>.</p>",
                    unsafe_allow_html=True,
                )
                su_code_input = st.text_input("Verification code", placeholder="123456", max_chars=6)
                err_slot = st.empty()
                confirm_submitted = st.form_submit_button("Verify and create account", type="primary", width="stretch")

                if confirm_submitted:
                    code_to_check = (su_code_input or "").strip()
                    if not code_to_check:
                        err_slot.markdown("<div class='lm-inline-err'>Please enter the 6-digit code from your email.</div>", unsafe_allow_html=True)
                    elif not verify_otp(verified_target, "signup_verify", code_to_check):
                        err_slot.markdown("<div class='lm-inline-err'>Invalid or expired verification code. Check your email and try again.</div>", unsafe_allow_html=True)
                    else:
                        u_data = st.session_state.get("su_cached_data", {})
                        if u_data.get("overwrite_id"):
                            delete_user_by_id(u_data["overwrite_id"])
                        ok, msg, new_user = register_user(
                            u_data.get("user", ""),
                            verified_target,
                            u_data.get("pwd", ""),
                            u_data.get("name", ""),
                            u_data.get("avatar", "👤"),
                        )
                        if ok and new_user:
                            st.session_state.pop("su_email_verified_target", None)
                            st.session_state.pop("su_cached_data", None)
                            sign_in(new_user)
                        else:
                            err_slot.markdown(f"<div class='lm-inline-err'>{msg}</div>", unsafe_allow_html=True)

            c_resend, c_back = st.columns(2)
            with c_resend:
                if st.button("Resend code", width="stretch", key="su_resend_btn"):
                    with st.spinner("Resending verification code..."):
                        new_code = create_otp(verified_target, "signup_verify", validity_minutes=15)
                        ok_r, msg_r = send_auth_email(verified_target, "[Lumen] Verify your email address", new_code, "Account Verification")
                    if ok_r:
                        st.markdown("<div class='lm-inline-ok'>A new verification code has been sent to your email.</div>", unsafe_allow_html=True)
                    else:
                        st.markdown(f"<div class='lm-inline-info'>{msg_r}</div>", unsafe_allow_html=True)
            with c_back:
                if st.button("Change email", width="stretch", key="su_back_edit_btn"):
                    st.session_state.pop("su_email_verified_target", None)
                    st.rerun()

        st.markdown("<div style='height:10px;'></div>", unsafe_allow_html=True)
        if st.button("Already have an account? Sign in", type="tertiary", key="link_signup_to_signin", width="stretch"):
            _set_auth_view("signin")

    # ------------------------------------------------------------------------- Forgot Password View
    elif view == "forgot":
        fp_target = st.session_state.get("fp_target_email")

        if not fp_target:
            with st.form("fp_request_form", border=True):
                st.markdown(
                    "<h2 style='margin:0 0 4px;font-size:1.3rem;font-weight:600;color:#1A1A1A;'>Reset your password</h2>"
                    "<p style='margin:0 0 18px;font-size:0.86rem;color:#4A5568;'>Enter your email address and we will send a 6-digit reset code.</p>",
                    unsafe_allow_html=True,
                )
                reset_ident = st.text_input("Email address", placeholder="name@example.com")
                err_slot = st.empty()
                req_btn = st.form_submit_button("Send reset code", type="primary", width="stretch")

                if req_btn:
                    clean_ri = (reset_ident or "").strip()
                    if not clean_ri:
                        err_slot.markdown("<div class='lm-inline-err'>Please enter your email address.</div>", unsafe_allow_html=True)
                    else:
                        with st.spinner("Sending reset code..."):
                            ok, msg, email_found = request_password_reset(clean_ri)
                        if ok and email_found:
                            st.session_state["fp_target_email"] = email_found
                            st.rerun()
                        else:
                            err_slot.markdown(f"<div class='lm-inline-err'>{msg}</div>", unsafe_allow_html=True)
        else:
            with st.form("reset_pwd_form", border=True):
                st.markdown(
                    "<h2 style='margin:0 0 6px;font-size:1.25rem;font-weight:600;color:#1A1A1A;'>Set a new password</h2>"
                    f"<p style='margin:0 0 18px;font-size:0.86rem;color:#4A5568;'>Enter the 6-digit code sent to <b>{fp_target}</b>.</p>",
                    unsafe_allow_html=True,
                )
                fp_code = st.text_input("Reset code", placeholder="123456", max_chars=6)
                np1, np2 = st.columns(2)
                new_pwd = np1.text_input("New password", type="password", placeholder="At least 6 characters")
                confirm_npwd = np2.text_input("Confirm password", type="password", placeholder="Re-enter password")
                err_slot = st.empty()

                reset_submit = st.form_submit_button("Reset password and Sign In", type="primary", width="stretch")

                if reset_submit:
                    if not (fp_code or "").strip():
                        err_slot.markdown("<div class='lm-inline-err'>Please enter the 6-digit reset code from your email.</div>", unsafe_allow_html=True)
                    elif not new_pwd or len(new_pwd) < 6:
                        err_slot.markdown("<div class='lm-inline-err'>New password must be at least 6 characters.</div>", unsafe_allow_html=True)
                    elif new_pwd != confirm_npwd:
                        err_slot.markdown("<div class='lm-inline-err'>Passwords do not match.</div>", unsafe_allow_html=True)
                    else:
                        ok, msg = reset_password_with_otp(fp_target, fp_code, new_pwd)
                        if ok:
                            target_em = fp_target
                            st.session_state.pop("fp_target_email", None)
                            ok_l, _, u = authenticate_user(target_em, new_pwd)
                            if ok_l and u:
                                sign_in(u)
                        else:
                            err_slot.markdown(f"<div class='lm-inline-err'>{msg}</div>", unsafe_allow_html=True)

            c_resend, c_back = st.columns(2)
            with c_resend:
                if st.button("Resend code", width="stretch", key="fp_resend_btn"):
                    with st.spinner("Resending password reset code..."):
                        new_code = create_otp(fp_target, "reset_password", validity_minutes=15)
                        ok_r, msg_r = send_auth_email(fp_target, "[Lumen] Reset your password", new_code, "Password Reset")
                    if ok_r:
                        st.markdown("<div class='lm-inline-ok'>A new reset code has been sent to your email.</div>", unsafe_allow_html=True)
                    else:
                        st.markdown(f"<div class='lm-inline-info'>{msg_r}</div>", unsafe_allow_html=True)
            with c_back:
                if st.button("Change email", width="stretch", key="fp_back_btn"):
                    st.session_state.pop("fp_target_email", None)
                    st.rerun()

        st.markdown("<div style='height:10px;'></div>", unsafe_allow_html=True)
        if st.button("Back to Sign in", type="tertiary", key="link_forgot_to_signin", width="stretch"):
            _set_auth_view("signin")

    # ------------------------------------------------------------------------- One-Time Code View
    elif view == "otp":
        otp_target = st.session_state.get("otp_target_email")

        if not otp_target:
            with st.form("otp_send_form", border=True):
                st.markdown(
                    "<h2 style='margin:0 0 4px;font-size:1.3rem;font-weight:600;color:#1A1A1A;'>Sign in with a one-time code</h2>"
                    "<p style='margin:0 0 18px;font-size:0.86rem;color:#4A5568;'>We will email a 6-digit code to your registered address.</p>",
                    unsafe_allow_html=True,
                )
                otp_email = st.text_input("Email address", placeholder="name@example.com")
                err_slot = st.empty()
                send_otp_btn = st.form_submit_button("Send sign-in code", type="primary", width="stretch")

                if send_otp_btn:
                    clean_oe = (otp_email or "").strip().lower()
                    if not clean_oe:
                        err_slot.markdown("<div class='lm-inline-err'>Please enter your email address.</div>", unsafe_allow_html=True)
                    elif "@" not in clean_oe or "." not in clean_oe.split("@", 1)[-1]:
                        err_slot.markdown("<div class='lm-inline-err'>Please enter a valid email address.</div>", unsafe_allow_html=True)
                    else:
                        with st.spinner("Sending sign-in code..."):
                            ok, msg = request_email_login_otp(clean_oe)
                        if ok:
                            st.session_state["otp_target_email"] = clean_oe
                            st.rerun()
                        else:
                            err_slot.markdown(f"<div class='lm-inline-err'>{msg}</div>", unsafe_allow_html=True)
        else:
            with st.form("otp_login_form", border=True):
                st.markdown(
                    "<h2 style='margin:0 0 6px;font-size:1.25rem;font-weight:600;color:#1A1A1A;'>Enter your one-time code</h2>"
                    f"<p style='margin:0 0 18px;font-size:0.86rem;color:#4A5568;'>We sent a 6-digit code to <b>{otp_target}</b>.</p>",
                    unsafe_allow_html=True,
                )
                code_entered = st.text_input("One-time code", placeholder="123456", max_chars=6)
                err_slot = st.empty()
                login_otp_submit = st.form_submit_button("Sign In", type="primary", width="stretch")

                if login_otp_submit:
                    if not (code_entered or "").strip():
                        err_slot.markdown("<div class='lm-inline-err'>Please enter the 6-digit code from your email.</div>", unsafe_allow_html=True)
                    else:
                        ok, msg, user_obj = login_with_email_otp(otp_target, code_entered)
                        if ok and user_obj:
                            st.session_state.pop("otp_target_email", None)
                            sign_in(user_obj)
                        else:
                            err_slot.markdown(f"<div class='lm-inline-err'>{msg}</div>", unsafe_allow_html=True)

            c_resend, c_back = st.columns(2)
            with c_resend:
                if st.button("Resend code", width="stretch", key="otp_resend_btn"):
                    with st.spinner("Resending sign-in code..."):
                        new_code = create_otp(otp_target, "email_login", validity_minutes=15)
                        ok_r, msg_r = send_auth_email(otp_target, "[Lumen] Your sign-in code", new_code, "One-Time Sign-In")
                    if ok_r:
                        st.markdown("<div class='lm-inline-ok'>A new sign-in code has been sent to your email.</div>", unsafe_allow_html=True)
                    else:
                        st.markdown(f"<div class='lm-inline-info'>{msg_r}</div>", unsafe_allow_html=True)
            with c_back:
                if st.button("Change email", width="stretch", key="otp_back_btn"):
                    st.session_state.pop("otp_target_email", None)
                    st.rerun()

        st.markdown("<div style='height:10px;'></div>", unsafe_allow_html=True)
        if st.button("Back to Sign in", type="tertiary", key="link_otp_to_signin", width="stretch"):
            _set_auth_view("signin")

    # Unique Lumen theme switcher (text-only, flat, integrated cleanly above footer)
    st.markdown("<div style='height:14px;'></div>", unsafe_allow_html=True)
    tc1, tc2 = st.columns([1.2, 2], vertical_alignment="center")
    with tc1:
        swatches = "".join(
            f"<span title='{name}' style='display:inline-block;width:10px;height:10px;border-radius:50%;"
            f"margin-right:5px;background:{THEMES[name]['primary']};"
            f"box-shadow:{'0 0 0 2px ' + p['text'] if name == active_theme else 'none'};'></span>"
            for name in available_themes
        )
        st.markdown(
            f"<div style='font-size:0.78rem;color:{p['muted']};font-weight:500;margin-bottom:4px;'>Appearance</div>"
            f"<div>{swatches}</div>",
            unsafe_allow_html=True,
        )
    with tc2:
        chosen_theme = st.selectbox(
            "Theme",
            available_themes,
            index=available_themes.index(active_theme),
            key="auth_theme_select",
            label_visibility="collapsed",
        )
        if chosen_theme != active_theme:
            st.session_state["auth_theme"] = chosen_theme
            st.rerun()

    st.markdown(
        """
        <div class="lm-mint-footer">
          <div class="lm-mint-footer-links">
            <span>Legal</span>
            <span>Privacy</span>
            <span>Security</span>
          </div>
          <div>&copy; 2026 Lumen Personal Finance. All rights reserved. Private local ledger.</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
