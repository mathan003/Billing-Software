import os
import sys
import logging
import threading
from datetime import datetime
from pathlib import Path
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone

logger = logging.getLogger("billing.email_utils")

DEFAULT_ADMIN_EMAIL = getattr(settings, "ADMIN_OTP_EMAIL", "mathan9361m@gmail.com")


def _record_outbox_log(recipient, otp_code, subject, status, details=""):
    """Persists an audit record to local email_outbox.log without logging the raw OTP value."""
    try:
        log_dir = Path(settings.BASE_DIR)
        outbox_file = log_dir / "email_outbox.log"
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(outbox_file, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] RECIPIENT={recipient} | STATUS={status} | DETAILS={details}\n")
    except Exception as e:
        logger.debug(f"Failed to write to email_outbox.log: {e}")


def _send_otp_email_worker(recipient_email, otp_code, client_username, device_name, device_id, ip_address):
    """Internal worker that actually constructs and dispatches the email strictly to the configured Admin OTP Email."""
    # Security rule: NEVER send OTP to client or user-entered emails; strictly use ADMIN_OTP_EMAIL only.
    configured_admin = getattr(settings, "ADMIN_OTP_EMAIL", "mathan9361m@gmail.com") or "mathan9361m@gmail.com"
    recipients = list(dict.fromkeys([
        r.strip() for r in str(configured_admin).split(",")
        if r and "@" in r
    ]))
    if not recipients:
        recipients = ["mathan9361m@gmail.com"]
    recipient_display = ", ".join(recipients)
    primary_recipient = recipients[0]
    subject = f"🔐 Admin Verification OTP: {otp_code} - MathanHub POS"

    # Plain text body
    text_content = f"""
============================================================
MATHANHUB SMARTBILLING POS - SYSTEM ACTIVATION OTP
============================================================

Your 6-Digit Admin Verification OTP is: {otp_code}

Activation Details:
- Client / User: {client_username or 'Not Specified'}
- Device Name: {device_name or 'Windows POS Terminal'}
- Hardware ID: {device_id or 'N/A'}
- IP Address: {ip_address or '127.0.0.1'}
- Generated Time: {datetime.now().strftime('%Y-%m-%d %I:%M:%S %p')}
- Expiration: Valid for 5 minutes

This OTP is required to activate and authorize the new POS computer.
Enter this code in the login verification screen or approve the device
directly in your Website Admin Panel.

Admin Email: {recipient_display}
Phone / WhatsApp: +91 9384098304
============================================================
"""

    # HTML formatted email body
    html_content = f"""
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color: #f1f5f9; margin: 0; padding: 20px; }}
        .email-card {{ max-width: 580px; margin: 0 auto; background: #ffffff; border-radius: 16px; overflow: hidden; box-shadow: 0 4px 20px rgba(0,0,0,0.08); border: 1px solid #e2e8f0; }}
        .header {{ background: linear-gradient(135deg, #1e3a8a 0%, #3b82f6 100%); color: #ffffff; padding: 28px 24px; text-align: center; }}
        .header h1 {{ margin: 0; font-size: 22px; font-weight: 700; letter-spacing: 0.5px; }}
        .header p {{ margin: 6px 0 0 0; font-size: 13px; opacity: 0.9; }}
        .body-content {{ padding: 28px 24px; }}
        .otp-box {{ background: #eff6ff; border: 2px dashed #3b82f6; border-radius: 12px; padding: 20px; text-align: center; margin: 20px 0; }}
        .otp-label {{ font-size: 13px; color: #1e40af; font-weight: 600; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 6px; }}
        .otp-code {{ font-size: 38px; font-weight: 800; letter-spacing: 10px; color: #1e3a8a; font-family: 'Courier New', Courier, monospace; margin: 8px 0; }}
        .otp-expiry {{ font-size: 12px; color: #dc2626; font-weight: 600; }}
        .details-table {{ width: 100%; border-collapse: collapse; margin-top: 16px; font-size: 13px; }}
        .details-table td {{ padding: 8px 12px; border-bottom: 1px solid #f1f5f9; }}
        .details-table td.label {{ color: #64748b; font-weight: 600; width: 35%; }}
        .details-table td.value {{ color: #1e293b; font-weight: 500; font-family: monospace; }}
        .footer {{ background: #f8fafc; padding: 18px 24px; text-align: center; font-size: 12px; color: #64748b; border-top: 1px solid #e2e8f0; }}
        .badge {{ display: inline-block; padding: 4px 10px; font-size: 11px; font-weight: 700; color: #1e40af; background: #dbeafe; border-radius: 20px; margin-bottom: 12px; }}
    </style>
</head>
<body>
    <div class="email-card">
        <div class="header">
            <h1>MathanHub SmartBilling POS</h1>
            <p>New System Activation Request (புதிய கணினி OTP கோரிக்கை)</p>
        </div>
        <div class="body-content">
            <div style="text-align: center;">
                <span class="badge">SECURITY VERIFICATION REQUIRED</span>
            </div>
            <p style="color: #334155; font-size: 14px; line-height: 1.5; margin: 0 0 16px 0; text-align: center;">
                A new computer/system has initiated an activation request for your POS software. 
                Use the 6-digit administrator code below to authorize this device:
            </p>
            <div class="otp-box">
                <div class="otp-label">Administrator 6-Digit OTP</div>
                <div class="otp-code">{otp_code}</div>
                <div class="otp-expiry">⏳ Valid for 5 minutes • Do not share with unauthorized persons</div>
            </div>
            <table class="details-table">
                <tr>
                    <td class="label">Client Account</td>
                    <td class="value"><strong>{client_username or 'Not Specified'}</strong></td>
                </tr>
                <tr>
                    <td class="label">Device Name</td>
                    <td class="value">{device_name or 'Windows POS Terminal'}</td>
                </tr>
                <tr>
                    <td class="label">Hardware ID</td>
                    <td class="value">{device_id[:16] if device_id else 'N/A'}...</td>
                </tr>
                <tr>
                    <td class="label">IP Address</td>
                    <td class="value">{ip_address or '127.0.0.1'}</td>
                </tr>
                <tr>
                    <td class="label">Requested At</td>
                    <td class="value">{datetime.now().strftime('%d %b %Y, %I:%M %p')}</td>
                </tr>
            </table>
        </div>
        <div class="footer">
            <p style="margin: 0 0 4px 0;">This email was automatically generated by MathanHub POS Security System.</p>
            <p style="margin: 0;">Authorized Admin Email: <strong>{recipient_display}</strong> • Support WhatsApp: +91 9384098304</p>
        </div>
    </div>
</body>
</html>
"""

    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", f"MathanHub POS <{primary_recipient}>")
    status_str = "PENDING"
    details_str = ""

    try:
        # Check if email host password or backend is ready
        host_user = getattr(settings, "EMAIL_HOST_USER", "")
        host_pass = getattr(settings, "EMAIL_HOST_PASSWORD", "")
        
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=from_email,
            to=recipients,
        )
        msg.attach_alternative(html_content, "text/html")

        if host_user and host_pass:
            msg.send(fail_silently=False)
            status_str = "SENT_SMTP"
            details_str = f"Successfully delivered via SMTP to {recipient_display}"
            logger.info(f"[EMAIL_OTP] {details_str} (OTP dispatched)")
        else:
            # SMTP credentials not configured yet, record in outbox log and activity log
            status_str = "RECORDED_OUTBOX"
            details_str = f"SMTP credentials not configured in EMAIL_HOST_PASSWORD. Recorded for {recipient_display}"
            logger.warning(f"[EMAIL_OTP] {details_str} (OTP dispatched)")

    except Exception as e:
        status_str = "FAILED_SMTP"
        details_str = f"SMTP error: {str(e)}"
        logger.error(f"[EMAIL_OTP] Failed to send email to {recipient_display}: {e}")

    # Record outbox log (without exposing raw OTP)
    _record_outbox_log(recipient_display, otp_code, subject, status_str, details_str)

    # Log to ActivityLog if Django models are available
    try:
        from .models import log_activity, ActivityLog
        log_activity(
            None,
            "DEVICE_OTP",
            f"Device authorization OTP requested for client '{client_username}' [{status_str}]: Dispatched to {recipient_display}. {details_str}",
            ip_address=ip_address or "127.0.0.1"
        )
    except Exception as act_err:
        logger.debug(f"ActivityLog notice in email worker: {act_err}")

    return status_str == "SENT_SMTP"


def send_otp_email(recipient_email=None, otp_code="", client_username="", device_name="", device_id="", ip_address="", is_async=True):
    """
    Public entry point to dispatch 6-Digit OTP email strictly to the administrator email
    (settings.ADMIN_OTP_EMAIL, default 'mathan9361m@gmail.com'). Client emails are never used.
    """
    recipient = getattr(settings, "ADMIN_OTP_EMAIL", "mathan9361m@gmail.com") or "mathan9361m@gmail.com"
    if not otp_code:
        logger.warning("send_otp_email called without otp_code.")
        return False

    if is_async:
        t = threading.Thread(
            target=_send_otp_email_worker,
            args=(recipient, otp_code, client_username, device_name, device_id, ip_address),
            daemon=True,
            name="SendOTPEmailThread"
        )
        t.start()
        return True
    else:
        return _send_otp_email_worker(recipient, otp_code, client_username, device_name, device_id, ip_address)
