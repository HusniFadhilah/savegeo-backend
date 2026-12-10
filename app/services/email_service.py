"""SMTP email helpers for transactional user-facing messages."""
from __future__ import annotations

import html
import logging
import re
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from typing import TypedDict, cast
from sqlalchemy.orm import Session

from app.core.config import get_settings

logger = logging.getLogger(__name__)


class EmailDeliveryError(RuntimeError):
    pass


@dataclass(frozen=True)
class _MailConfig:
    mail_mailer: str
    mail_host: str
    mail_port: int
    mail_username: str
    mail_password: str
    mail_encryption: str
    mail_from_address: str
    mail_from_name: str
    app_name: str


class _MailConfigValues(TypedDict):
    mail_mailer: str
    mail_host: str
    mail_port: int
    mail_username: str
    mail_password: str
    mail_encryption: str
    mail_from_address: str
    mail_from_name: str


def _effective_mail_config(db: Session | None = None) -> _MailConfig:
    """Resolve admin-managed SMTP values, with environment defaults as fallback."""
    settings = get_settings()
    values = {
        "mail_mailer": settings.mail_mailer,
        "mail_host": settings.mail_host,
        "mail_port": settings.mail_port,
        "mail_username": settings.mail_username,
        "mail_password": settings.mail_password,
        "mail_encryption": settings.mail_encryption,
        "mail_from_address": settings.mail_from_address,
        "mail_from_name": settings.mail_from_name,
    }
    if db is not None:
        from app.services import config_service

        for field, key in (
            ("mail_mailer", "mail.mailer"),
            ("mail_host", "mail.host"),
            ("mail_port", "mail.port"),
            ("mail_username", "mail.username"),
            ("mail_password", "mail.password"),
            ("mail_encryption", "mail.encryption"),
            ("mail_from_address", "mail.from_address"),
            ("mail_from_name", "mail.from_name"),
        ):
            stored = config_service.get_setting(db, key, None)
            if stored is not None:
                values[field] = stored
    from app.core.logging_security import register_secret

    register_secret(values["mail_password"])
    return _MailConfig(**cast(_MailConfigValues, values), app_name=settings.app_name)


def validate_mail_config_updates(updates: dict[str, object]) -> dict[str, str]:
    """Validate SMTP settings without including submitted values in errors."""
    errors: dict[str, str] = {}
    for key, value in updates.items():
        if not key.startswith("mail."):
            continue
        text = str(value or "").strip()
        if key == "mail.mailer" and text.lower() != "smtp":
            errors[key] = "MAIL_MAILER saat ini hanya mendukung smtp."
        elif key == "mail.host" and text:
            valid_host = len(text) <= 253 and bool(re.fullmatch(
                r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?))*\.?",
                text,
            ))
            if not valid_host:
                errors[key] = "MAIL_HOST harus berupa nama host SMTP yang valid, tanpa skema atau kredensial."
        elif key == "mail.port":
            try:
                port = int(text)
            except (TypeError, ValueError):
                port = 0
            if not 1 <= port <= 65535:
                errors[key] = "MAIL_PORT harus berupa angka dari 1 sampai 65535."
        elif key == "mail.username":
            if len(text) > 320 or any(ord(char) < 32 or ord(char) == 127 for char in text):
                errors[key] = "MAIL_USERNAME terlalu panjang atau berisi karakter kontrol."
        elif key == "mail.password":
            raw = str(value or "")
            if len(raw) > 4096 or any(char in raw for char in "\r\n\x00"):
                errors[key] = "MAIL_PASSWORD terlalu panjang atau berisi karakter baris yang tidak diizinkan."
        elif key == "mail.encryption" and text.lower() not in {"tls", "ssl"}:
            errors[key] = "MAIL_ENCRYPTION harus berupa tls atau ssl agar kredensial terlindungi saat dikirim."
        elif key == "mail.from_address" and text:
            valid_address = len(text) <= 254 and bool(re.fullmatch(
                r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+",
                text,
            ))
            if not valid_address:
                errors[key] = "MAIL_FROM_ADDRESS harus berupa satu alamat email yang valid."
        elif key == "mail.from_name":
            raw = str(value or "")
            if len(raw) > 200 or any(char in raw for char in "\r\n\x00"):
                errors[key] = "MAIL_FROM_NAME terlalu panjang atau berisi karakter kontrol."
    return errors


def _from_name(mail: _MailConfig) -> str:
    name = mail.mail_from_name.strip()
    if not name or name == "${APP_NAME}":
        return mail.app_name
    return name


def _sender(mail: _MailConfig) -> str:
    address = mail.mail_from_address or mail.mail_username
    if not address:
        raise EmailDeliveryError("MAIL_FROM_ADDRESS atau MAIL_USERNAME belum dikonfigurasi.")
    return f"{_from_name(mail)} <{address}>"


def _smtp_send(message: EmailMessage, request_id: str | None = None, *, db: Session | None = None) -> None:
    try:
        settings = _effective_mail_config(db)
    except Exception as exc:  # noqa: BLE001 - database/keyring details must not reach email callers
        logger.warning(
            "SMTP configuration unavailable request_id=%s error_type=%s",
            request_id or "unknown",
            type(exc).__name__,
        )
        raise EmailDeliveryError("Konfigurasi SMTP belum dapat dibaca.") from exc
    errors = validate_mail_config_updates({
        "mail.mailer": settings.mail_mailer,
        "mail.host": settings.mail_host,
        "mail.port": settings.mail_port,
        "mail.username": settings.mail_username,
        "mail.password": settings.mail_password,
        "mail.encryption": settings.mail_encryption,
        "mail.from_address": settings.mail_from_address,
        "mail.from_name": settings.mail_from_name,
    })
    if errors:
        raise EmailDeliveryError("Konfigurasi SMTP tidak valid.")
    if settings.mail_mailer.lower() != "smtp":
        raise EmailDeliveryError("Hanya MAIL_MAILER=smtp yang didukung saat ini.")
    if not settings.mail_host:
        raise EmailDeliveryError("MAIL_HOST belum dikonfigurasi.")
    if settings.mail_username and not settings.mail_password:
        raise EmailDeliveryError("MAIL_PASSWORD belum dikonfigurasi.")
    if settings.mail_password and not settings.mail_username:
        raise EmailDeliveryError("MAIL_USERNAME belum dikonfigurasi.")

    try:
        encryption = settings.mail_encryption.strip().lower()
        smtp_client: smtplib.SMTP
        if encryption in {"ssl", "smtps"}:
            smtp_client = smtplib.SMTP_SSL(
                settings.mail_host,
                settings.mail_port,
                timeout=30,
                context=ssl.create_default_context(),
            )
        elif encryption in {"tls", "starttls"}:
            smtp_client = smtplib.SMTP(settings.mail_host, settings.mail_port, timeout=30)
        else:
            raise EmailDeliveryError("MAIL_ENCRYPTION harus berupa tls atau ssl.")

        with smtp_client as smtp:
            if encryption in {"tls", "starttls"}:
                smtp.starttls(context=ssl.create_default_context())
            if settings.mail_username:
                smtp.login(settings.mail_username, settings.mail_password)
            smtp.send_message(message)
    except EmailDeliveryError:
        raise
    except Exception as exc:  # noqa: BLE001 - normalize SMTP/library errors for route handlers
        logger.warning(
            "SMTP delivery failed request_id=%s error_type=%s smtp_code=%s: %s",
            request_id or "unknown",
            type(exc).__name__,
            getattr(exc, "smtp_code", None),
        )
        # SMTP replies can echo submitted values; never log the raw exception text.
        raise EmailDeliveryError(f"SMTP delivery failed ({type(exc).__name__})") from exc


def send_password_reset_email(
    to_address: str, username: str, reset_url: str, *, request_id: str | None = None, db: Session | None = None
) -> None:
    settings = get_settings()
    app_name = html.escape(settings.app_name)
    safe_username = html.escape(username)
    safe_url = html.escape(reset_url, quote=True)
    expiry_minutes = settings.password_reset_token_expire_minutes

    subject = f"Reset Password {settings.app_name}"
    text = (
        f"Halo {username},\n\n"
        f"Kami menerima permintaan reset password untuk akun {settings.app_name} Anda.\n"
        f"Buka link berikut dalam {expiry_minutes} menit:\n{reset_url}\n\n"
        "Jika Anda tidak meminta reset password, abaikan email ini."
    )
    html_body = f"""\
<!doctype html>
<html lang="id">
  <body style="margin:0;background:#eef6f0;font-family:Inter,Segoe UI,Arial,sans-serif;color:#173823;">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#eef6f0;padding:32px 12px;">
      <tr>
        <td align="center">
          <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:560px;background:#ffffff;border-radius:18px;overflow:hidden;border:1px solid #d9eadf;box-shadow:0 18px 48px rgba(23,56,35,0.16);">
            <tr>
              <td style="padding:30px 30px 24px;background:linear-gradient(135deg,#1b5e20,#2e7d32);color:#ffffff;">
                <div style="font-size:13px;letter-spacing:.08em;text-transform:uppercase;opacity:.82;">{app_name}</div>
                <h1 style="margin:10px 0 0;font-size:28px;line-height:1.2;">Reset password akun Anda</h1>
                <p style="margin:10px 0 0;font-size:15px;line-height:1.6;color:#dff7e5;">Link aman ini hanya berlaku {expiry_minutes} menit.</p>
              </td>
            </tr>
            <tr>
              <td style="padding:30px;">
                <p style="margin:0 0 14px;font-size:16px;">Halo <strong>{safe_username}</strong>,</p>
                <p style="margin:0 0 22px;font-size:15px;line-height:1.7;color:#415947;">
                  Kami menerima permintaan untuk mengganti password akun Anda. Klik tombol di bawah untuk membuat password baru.
                </p>
                <p style="margin:0 0 26px;text-align:center;">
                  <a href="{safe_url}" style="display:inline-block;background:#2e7d32;color:#ffffff;text-decoration:none;font-weight:700;padding:13px 22px;border-radius:999px;box-shadow:0 8px 18px rgba(46,125,50,0.26);">Buat Password Baru</a>
                </p>
                <div style="padding:14px 16px;border-radius:12px;background:#f8faf8;border:1px solid #e2ece4;color:#52665a;font-size:13px;line-height:1.6;">
                  Jika tombol tidak bisa dibuka, salin link ini ke browser:<br>
                  <a href="{safe_url}" style="color:#1b5e20;word-break:break-all;">{safe_url}</a>
                </div>
                <p style="margin:22px 0 0;font-size:13px;line-height:1.6;color:#6b7b70;">
                  Jika Anda tidak meminta reset password, abaikan email ini. Password lama tetap berlaku sampai Anda membuat password baru.
                </p>
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </body>
</html>
"""

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = _sender(_effective_mail_config(db))
    message["To"] = to_address
    message.set_content(text)
    message.add_alternative(html_body, subtype="html")
    _smtp_send(message, request_id=request_id, db=db)
