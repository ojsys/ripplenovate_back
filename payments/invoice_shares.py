"""Sending a quote's invoice to the organisation that will pay it.

Optional by construction: nothing in the lifecycle waits for a share, and a
project that never has one behaves exactly as before. The signed-in client can
still pay their own invoice alongside any number of shared links — whichever
lands first moves the project to Paid, and every link then reads as settled.
"""
import logging
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from projects.access import can_pay
from projects.models import Project

from .models import InvoiceShare

# Long enough to stop a double-click or an impatient resend mailing the same
# payer five copies; short enough that "I've sent it again" is still true.
RESEND_COOLDOWN = timedelta(seconds=60)


logger = logging.getLogger("ripple")


class ShareError(Exception):
    pass


def _deliver(item):
    """Email the invoice, turning a mail failure into a message for the sender."""
    from . import notifications

    try:
        notifications.notify_invoice_shared(item)
    except Exception as exc:  # SMTP refusals, timeouts, a PDF that won't render
        logger.error("Invoice email to %s failed (%s): %s",
                     item.payer_email, item.project.code, exc)
        raise ShareError(
            f"The invoice couldn't be emailed to {item.payer_email}: {exc}. "
            "Nothing was sent — check the address, or ask an admin to run the "
            "email test.") from exc


def can_share(user, project):
    """Who may send a project's invoice to a third-party payer.

    The client side — the named client or any client seat at their company,
    exactly the people who may pay it themselves — and, on the delivery side,
    the lead who quoted it and the business developer who brought it in. Being
    a lead somewhere else on the platform is not enough: the invoice names a
    price and a client, and that belongs to this project's people.
    """
    if not user.is_authenticated:
        return False
    if user.is_superuser or can_pay(user, project):
        return True
    if (project.lead_id == user.id and user.role == user.Role.DELIVERY_LEAD
            and user.is_approved):
        return True
    return project.business_developer_id == user.id


def is_shareable(project):
    """Only a finished, unpaid quote is an invoice worth sending."""
    return project.stage == Project.Stage.QUOTED and project.quote_usd > 0


def new_token():
    # 32 bytes ≈ 43 URL-safe characters: the link is the payer's only key, so
    # it has to be beyond guessing rather than merely hard to guess.
    return secrets.token_urlsafe(32)


def share(project, user, email, name="", note=""):
    """Create (or re-send) a share and email the invoice. Returns the share.

    Sending to an address that already has a live link re-sends that link
    rather than minting a second one, so a payer never holds two "different"
    invoices for the same bill.
    """
    from projects.views import log_activity

    if not is_shareable(project):
        raise ShareError("Only a quoted, unpaid invoice can be sent for payment.")
    email = email.strip().lower()
    existing = project.invoice_shares.filter(
        payer_email__iexact=email, revoked_at__isnull=True).first()
    if existing:
        if name:
            existing.payer_name = name
        if note:
            existing.note = note
        existing.save(update_fields=["payer_name", "note"])
        return resend(existing, user)

    # One transaction around create-and-send: if the email fails, the share
    # is rolled back rather than sitting on the project looking "sent".
    with transaction.atomic():
        item = InvoiceShare.objects.create(
            project=project, payer_email=email, payer_name=name.strip(),
            note=note.strip(), token=new_token(), sent_by=user,
            last_sent_at=timezone.now(),
        )
        _deliver(item)
    log_activity(project, user,
                 f"Sent the invoice to {item.payer_name or email} for payment.")
    return item


def resend(item, user):
    if not item.is_active:
        raise ShareError("That link was withdrawn. Send the invoice again instead.")
    if not is_shareable(item.project):
        raise ShareError("This invoice is no longer awaiting payment.")
    now = timezone.now()
    if item.last_sent_at and now - item.last_sent_at < RESEND_COOLDOWN:
        raise ShareError("It was only just sent — give it a minute before resending.")
    _deliver(item)
    item.last_sent_at = now
    item.save(update_fields=["last_sent_at"])
    return item


def revoke(item, user):
    from projects.views import log_activity

    if item.revoked_at:
        return item
    item.revoked_at = timezone.now()
    item.save(update_fields=["revoked_at"])
    log_activity(item.project, user,
                 f"Withdrew the payment link sent to {item.payer_email}.")
    return item


def for_token(token):
    """The live share behind a public link, or None."""
    if not token:
        return None
    return (InvoiceShare.objects
            .select_related("project", "project__client", "project__organisation")
            .filter(token=token, revoked_at__isnull=True).first())
