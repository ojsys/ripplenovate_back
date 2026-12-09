"""Checking that the platform can actually send email.

Every notification is sent with failures logged rather than raised, which is
right for a request but means a broken mail setup is invisible from the app.
This is the one place that sends on purpose, synchronously, and reports
exactly what the mail server said: from the admin's Email test page
(`/api/admin/email-test`) or `manage.py send_test_email` on the server.
"""
import time

from django.conf import settings
from django.utils import timezone

from .mailer import brand_name, send_brand_email


def config_summary():
    """The settings mail goes out with. Never the password, only whether one is set."""
    backend = settings.EMAIL_BACKEND
    return {
        "backend": backend,
        "delivers": "console" not in backend and "locmem" not in backend
                    and "dummy" not in backend,
        "host": getattr(settings, "EMAIL_HOST", ""),
        "port": getattr(settings, "EMAIL_PORT", None),
        "use_tls": bool(getattr(settings, "EMAIL_USE_TLS", False)),
        "use_ssl": bool(getattr(settings, "EMAIL_USE_SSL", False)),
        "username": getattr(settings, "EMAIL_HOST_USER", ""),
        "password_set": bool(getattr(settings, "EMAIL_HOST_PASSWORD", "")),
        "timeout": getattr(settings, "EMAIL_TIMEOUT", None),
        "from_email": settings.DEFAULT_FROM_EMAIL,
    }


def warnings_for(config):
    """Common misconfigurations, spotted before anything is sent."""
    notes = []
    if not config["delivers"]:
        notes.append(
            f"EMAIL_BACKEND is {config['backend']}: emails are not delivered "
            "anywhere (the console backend only prints them to the server log). "
            "This is normal on a development machine.")
        return notes
    if not config["host"]:
        notes.append("EMAIL_HOST is empty.")
    if config["use_tls"] and config["use_ssl"]:
        notes.append("EMAIL_USE_TLS and EMAIL_USE_SSL are both on; only one may be.")
    if config["port"] == 465 and not config["use_ssl"]:
        notes.append("Port 465 needs EMAIL_USE_SSL=True and EMAIL_USE_TLS=False.")
    if config["port"] == 587 and config["use_ssl"]:
        notes.append("Port 587 needs EMAIL_USE_TLS=True, not EMAIL_USE_SSL.")
    if config["username"] and not config["password_set"]:
        notes.append("EMAIL_HOST_USER is set but EMAIL_HOST_PASSWORD is empty.")
    return notes


def _sample_project(project_id=None):
    from projects.models import Project

    qs = Project.objects.exclude(quote_usd=0).select_related(
        "client", "organisation", "lead")
    if project_id:
        return qs.filter(pk=project_id).first()
    return (qs.filter(stage=Project.Stage.QUOTED).first() or qs.first())


def send_test(to, kind="basic", project_id=None, sender=None):
    """Send one test email now and report the outcome.

    `kind="invoice"` sends the exact invoice email an outside payer receives,
    PDF attached, for a real project (marked as a test, with a dead link), so
    the attachment, size and wording all go through the real mail server.
    """
    config = config_summary()
    result = {"ok": False, "to": to, "kind": kind, "config": config,
              "warnings": warnings_for(config)}
    started = time.monotonic()
    try:
        if kind == "invoice":
            from payments.models import InvoiceShare
            from payments.notifications import notify_invoice_shared

            project = _sample_project(project_id)
            if not project:
                result["detail"] = ("No project with a quote exists to build a "
                                    "sample invoice from.")
                return result
            share = InvoiceShare(  # never saved: the link in it is dead
                project=project, payer_email=to, payer_name="Test recipient",
                token="TEST-LINK-NOT-VALID", sent_by=sender)
            notify_invoice_shared(share, test=True)
            result["project"] = project.code
        else:
            send_brand_email(
                subject=f"[TEST] Email check from {brand_name()}",
                to=to,
                heading="Test email: delivery works",
                paragraphs=[
                    "This is a test email from the platform's email check.",
                    f"Sent {timezone.now():%d %b %Y %H:%M} UTC via "
                    f"{config['host'] or config['backend']}.",
                    "If you can read this, outgoing email is working. If it "
                    "landed in spam, mark it as not spam.",
                ],
                notify=False,
                fail_silently=False,
            )
    except Exception as exc:  # report it; that is the whole point of this
        result["detail"] = f"{type(exc).__name__}: {exc}"
        result["seconds"] = round(time.monotonic() - started, 2)
        return result
    result["ok"] = True
    result["seconds"] = round(time.monotonic() - started, 2)
    result["detail"] = (
        "Accepted by the mail server. Check the inbox (and spam folder) of "
        f"{to}." if config["delivers"] else
        "Generated, but the current backend does not deliver email; see the "
        "warning above.")
    return result
