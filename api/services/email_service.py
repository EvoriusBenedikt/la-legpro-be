import html
import logging
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

logger = logging.getLogger(__name__)

SMTP_SERVER = os.environ.get("SMTP_SERVER", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", 587))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")  # Google App Password
ALERT_RECIPIENT_EMAIL = os.environ.get("ALERT_RECIPIENT_EMAIL", "")

_INIT_SMTP_SERVER = SMTP_SERVER
_INIT_SMTP_PORT = SMTP_PORT
_INIT_SMTP_USER = SMTP_USER
_INIT_SMTP_PASS = SMTP_PASS


def _resolve_smtp_settings() -> tuple[str, int, str, str]:
    server = SMTP_SERVER if SMTP_SERVER != _INIT_SMTP_SERVER else os.environ.get("SMTP_SERVER", SMTP_SERVER)
    raw_port = SMTP_PORT if SMTP_PORT != _INIT_SMTP_PORT else os.environ.get("SMTP_PORT", SMTP_PORT)
    user = SMTP_USER if SMTP_USER != _INIT_SMTP_USER else os.environ.get("SMTP_USER", "")
    password = SMTP_PASS if SMTP_PASS != _INIT_SMTP_PASS else os.environ.get("SMTP_PASS", "")
    return server, int(raw_port), user, password


def send_alert_email(subject: str, html_body: str):
    """
    Sends an HTML email alert using the configured SMTP settings.
    """
    if not SMTP_USER or not SMTP_PASS or not ALERT_RECIPIENT_EMAIL:
        logger.warning("SMTP credentials or recipient email not configured. Skipping email alert.")
        return False

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = ALERT_RECIPIENT_EMAIL

    part = MIMEText(html_body, "html")
    msg.attach(part)

    try:
        server = smtplib.SMTP(SMTP_SERVER, SMTP_PORT)
        server.starttls()
        server.login(SMTP_USER, SMTP_PASS)
        server.sendmail(SMTP_USER, ALERT_RECIPIENT_EMAIL, msg.as_string())
        server.quit()
        logger.info(f"Alert email sent successfully to {ALERT_RECIPIENT_EMAIL}")
        return True
    except Exception as e:
        logger.error(f"Failed to send email alert: {e}")
        return False


def send_invite_email(
    to_email: str,
    company_name: str,
    role_label: str,
    invite_url: str,
    inviter_name: str = "",
) -> bool:
    """Send an HTML company invitation email via SMTP if configured."""
    smtp_server, smtp_port, smtp_user, smtp_pass = _resolve_smtp_settings()
    recipient = (to_email or "").strip()
    if not recipient or not smtp_user or not smtp_pass:
        logger.warning("SMTP credentials not configured or empty recipient. Skipping invitation email.")
        return False

    safe_company = html.escape(company_name or "", quote=True)
    safe_role = html.escape(role_label or "", quote=True)
    safe_url = html.escape(invite_url or "", quote=True)
    safe_inviter = html.escape((inviter_name or "").strip(), quote=True)
    inviter_clause = (
        f" oleh <strong>{safe_inviter}</strong>" if safe_inviter else ""
    )

    html_body = (
        f"<div style=\"font-family: Arial, sans-serif; line-height: 1.5; color: #1e293b;\">"
        f"<h2>Undangan Bergabung ke {safe_company}</h2>"
        f"<p>Anda telah diundang{inviter_clause} untuk bergabung ke ruang kerja "
        f"<strong>{safe_company}</strong> di LA LegPro dengan peran <strong>{safe_role}</strong>.</p>"
        f"<p><a href=\"{safe_url}\" style=\"display: inline-block; padding: 10px 18px; "
        f"background-color: #2563eb; color: #ffffff; text-decoration: none; border-radius: 6px;\">"
        f"Terima Undangan</a></p>"
        f"<p>Atau buka tautan berikut di browser Anda:</p>"
        f"<p><a href=\"{safe_url}\">{safe_url}</a></p>"
        f"<p style=\"color: #64748b; font-size: 12px;\">Tautan undangan berlaku selama 7 hari.</p>"
        f"</div>"
    )

    safe_subject_company = (company_name or "").replace("\r", " ").replace("\n", " ").strip()
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"Undangan Bergabung ke {safe_subject_company} — LA LegPro"
    msg["From"] = smtp_user
    msg["To"] = recipient
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        server = smtplib.SMTP(smtp_server, smtp_port)
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.sendmail(smtp_user, recipient, msg.as_string())
        server.quit()
        logger.info("Invitation email sent successfully to %s", recipient)
        return True
    except Exception as e:
        logger.error("Failed to send invitation email: %s", e)
        return False
