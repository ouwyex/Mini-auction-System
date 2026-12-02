"""E-mail for password reset links.

Without settings the site has no mail server: messages are printed to the server console
(on PythonAnywhere they appear in the error log). Set MAIL_SERVER, MAIL_USERNAME, MAIL_PASSWORD
and optionally MAIL_PORT (default 587) and MAIL_FROM to send real e-mail over SMTP with STARTTLS,
for example through a Gmail account with an app password.

The last messages are also kept in `outbox` so tests can read them.
"""
from email.message import EmailMessage
import os
import smtplib
import sys

outbox = []


def _smtp_settings():
    server = os.environ.get("MAIL_SERVER")
    if not server:
        return None
    return {
        "server": server,
        "port": int(os.environ.get("MAIL_PORT") or 587),
        "username": os.environ.get("MAIL_USERNAME", ""),
        "password": os.environ.get("MAIL_PASSWORD", ""),
        "sender": os.environ.get("MAIL_FROM") or os.environ.get("MAIL_USERNAME", ""),
    }


def send(to, subject, body):
    outbox.append({"to": to, "subject": subject, "body": body})
    del outbox[:-50]
    settings = _smtp_settings()
    if settings is None:
        print(f"\n--- E-mail to {to}: {subject}\n{body}\n---", file=sys.stderr, flush=True)
        return
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = settings["sender"], to, subject
    message.set_content(body)
    try:
        with smtplib.SMTP(settings["server"], settings["port"], timeout=15) as smtp:
            smtp.starttls()
            if settings["username"]:
                smtp.login(settings["username"], settings["password"])
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException) as error:
        # The page still says "a link is on its way" (it never reveals whether an account exists),
        # so a failed send is logged for the site owner instead of shown to the visitor.
        print(f"\n--- Could not send e-mail to {to}: {error}", file=sys.stderr, flush=True)
