import os
import smtplib
import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

logger = logging.getLogger(__name__)

SMTP_SERVER = os.getenv("SMTP_SERVER", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SENDER_EMAIL = os.getenv("SENDER_EMAIL", "nidhiiyadav2k@gmail.com")
SENDER_PASSWORD = os.getenv("SENDER_PASSWORD", "trjw dgwk iikq aoqt")
SMTP_USE_TLS = os.getenv("SMTP_USE_TLS", "true").lower() in ("true", "1", "yes")
SMTP_USE_SSL = os.getenv("SMTP_USE_SSL", "false").lower() in ("true", "1", "yes") or SMTP_PORT == 465


def send_password_reset_email(to_email: str, reset_url: str) -> bool:
    """
    Sends a password reset email using Python's standard smtplib.
    Works reliably on headless Linux cloud servers without GUI desktop/keyring dependencies.
    """
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = "Password Reset – Portfolio Tracker"
        msg["From"] = SENDER_EMAIL
        msg["To"] = to_email

        plain_text = (
            f"Hello,\n\n"
            f"We received a request to reset the password for your Portfolio Tracker account.\n\n"
            f"Click or copy this link to reset your password:\n{reset_url}\n\n"
            f"This link will expire in 1 hour.\n\n"
            f"If you did not request a password reset, please ignore this email."
        )

        html_content = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 20px; }}
    .card {{ max-width: 560px; margin: 20px auto; background-color: #ffffff; border-radius: 8px; border: 1px solid #e2e8f0; padding: 32px; box-shadow: 0 2px 8px rgba(0,0,0,0.05); }}
    .btn {{ display: inline-block; background-color: #2563eb; color: #ffffff !important; padding: 12px 24px; text-decoration: none; border-radius: 6px; font-weight: 600; font-size: 15px; margin: 20px 0; }}
    .link-box {{ background-color: #f1f5f9; padding: 12px; border-radius: 6px; font-size: 13px; color: #1e293b; word-break: break-all; margin-top: 10px; }}
    .footer {{ margin-top: 28px; font-size: 12px; color: #64748b; border-top: 1px solid #e2e8f0; padding-top: 16px; }}
  </style>
</head>
<body>
  <div class="card">
    <h2 style="color: #1e293b; margin-top: 0;">Password Reset Request</h2>
    <p style="color: #475569; font-size: 15px; line-height: 1.5;">
      We received a request to reset the password for your Portfolio Tracker account.
    </p>
    <div style="text-align: center;">
      <a href="{reset_url}" class="btn" target="_blank">Reset Password</a>
    </div>
    <p style="color: #64748b; font-size: 13px;">
      If the button above does not work, copy and paste this link into your browser:
    </p>
    <div class="link-box">
      <a href="{reset_url}" style="color: #2563eb; text-decoration: none;">{reset_url}</a>
    </div>
    <div class="footer">
      <p style="margin: 0;">This link is valid for 1 hour. If you didn't request a password reset, you can safely ignore this email.</p>
    </div>
  </div>
</body>
</html>
"""
        msg.attach(MIMEText(plain_text, "plain", "utf-8"))
        msg.attach(MIMEText(html_content, "html", "utf-8"))

        if SMTP_USE_SSL:
            with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, timeout=20) as server:
                server.login(SENDER_EMAIL, SENDER_PASSWORD)
                server.sendmail(SENDER_EMAIL, [to_email], msg.as_string())
        else:
            with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=20) as server:
                if SMTP_USE_TLS:
                    server.starttls()
                server.login(SENDER_EMAIL, SENDER_PASSWORD)
                server.sendmail(SENDER_EMAIL, [to_email], msg.as_string())

        logger.info(f"[Email] Password reset email sent to {to_email}")
        return True
    except Exception as e:
        logger.error(f"[Email] Failed to send password reset email to {to_email}: {e}")
        return False