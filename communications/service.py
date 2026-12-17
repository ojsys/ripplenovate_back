"""Composing, previewing and sending admin emails.

Sending is done in batches: `send_batch` sends up to `BATCH_SIZE` waiting
recipients over one SMTP connection and returns progress. The compose page
calls it repeatedly until nothing is left, and `manage.py send_pending_emails`
finishes anything a closed tab left behind.
"""
import logging
import mimetypes
import re
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import EmailMultiAlternatives, get_connection
from django.db import transaction
from django.utils import timezone

from accounts.uploads import PROJECT_EXTENSIONS
from ripple.mailer import render_brand_email

from .models import AdminEmail, AdminEmailAttachment, AdminEmailRecipient

User = get_user_model()
logger = logging.getLogger("ripple")

BATCH_SIZE = 20
MAX_RECIPIENTS = 5000
MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # all files together
# A row claimed this long ago and still "sending" belongs to a request that
# died part-way; it is safe to try again.
STALE_CLAIM = timedelta(minutes=10)

ROLE_LABELS = {
    User.Role.CLIENT: "Clients",
    User.Role.EXPERT: "Experts",
    User.Role.DELIVERY_LEAD: "Delivery leads",
    User.Role.BUSINESS_DEV: "Business developers",
}

EMAIL_SPLIT = re.compile(r"[\s,;]+")


class ComposeError(Exception):
    pass


# --- recipients ---------------------------------------------------------------

def parse_emails(raw):
    """Addresses typed or pasted in any reasonable way: commas, semicolons,
    spaces or one per line. Returns (valid, invalid)."""
    from django.core.validators import validate_email
    from django.core.exceptions import ValidationError

    valid, invalid = [], []
    items = raw if isinstance(raw, (list, tuple)) else EMAIL_SPLIT.split(raw or "")
    for item in items:
        item = (item or "").strip().strip("<>").lower()
        if not item:
            continue
        try:
            validate_email(item)
        except ValidationError:
            invalid.append(item)
        else:
            valid.append(item)
    return valid, invalid


def audience_users(roles=(), all_users=False):
    qs = User.objects.filter(is_active=True).exclude(email="")
    if all_users:
        return qs
    roles = [r for r in roles or () if r in ROLE_LABELS]
    if not roles:
        return qs.none()
    return qs.filter(role__in=roles)


def resolve_recipients(emails=(), roles=(), all_users=False):
    """[(email, name, user)], one per address however many ways it was chosen."""
    found = {}
    for user in audience_users(roles, all_users).only("id", "email", "full_name"):
        key = user.email.lower()
        found.setdefault(key, (user.email, user.full_name or "", user))
    typed = [e for e in emails if e.lower() not in found]
    if typed:
        known = {u.email.lower(): u for u in User.objects.filter(email__in=typed)}
        for email in typed:
            user = known.get(email.lower())
            found.setdefault(email.lower(), (email, user.full_name if user else "", user))
    return list(found.values())


def audience_counts():
    counts = {role: audience_users([role]).count() for role in ROLE_LABELS}
    return {
        "roles": [{"value": r, "label": label, "count": counts[r]}
                  for r, label in ROLE_LABELS.items()],
        "all_users": audience_users(all_users=True).count(),
    }


# --- content ------------------------------------------------------------------

def paragraphs_for(body, name=""):
    """Split on blank lines and fill in `{name}`."""
    first = (name or "").strip().split(" ")[0] if name else ""
    text = (body or "").replace("\r\n", "\n").replace("{name}", first or "there")
    return [p.strip("\n") for p in re.split(r"\n\s*\n", text) if p.strip()]


def render(subject, heading, body, cta_label="", cta_url="", name=""):
    cta = (cta_label.strip(), cta_url.strip()) if cta_label and cta_url else None
    return render_brand_email(heading or subject, paragraphs_for(body, name), cta)


def validate_attachments(files):
    files = list(files or [])
    if len(files) > MAX_ATTACHMENTS:
        raise ComposeError(f"At most {MAX_ATTACHMENTS} attachments per email.")
    total = 0
    for f in files:
        suffix = Path(f.name).suffix.lower()
        if suffix not in PROJECT_EXTENSIONS:
            raise ComposeError(f"“{f.name}” isn't a file type that can be attached.")
        total += f.size
    if total > MAX_ATTACHMENT_BYTES:
        raise ComposeError(
            f"Attachments must total under {MAX_ATTACHMENT_BYTES // (1024 * 1024)}MB.")
    return files


def _mimetype(name, given=""):
    return given or mimetypes.guess_type(name)[0] or "application/octet-stream"


def build_message(email, *, subject, heading, body, cta_label, cta_url, reply_to,
                  attachments, name="", connection=None):
    text, html = render(subject, heading, body, cta_label, cta_url, name)
    msg = EmailMultiAlternatives(
        subject, text, settings.DEFAULT_FROM_EMAIL, [email],
        reply_to=[reply_to] if reply_to else None, connection=connection,
    )
    msg.attach_alternative(html, "text/html")
    for filename, content, mimetype in attachments:
        msg.attach(filename, content, mimetype)
    return msg


# --- composing and sending ----------------------------------------------------

def create(sender, data, files=()):
    """Save a new email and its recipient list. Sending starts separately."""
    files = validate_attachments(files)
    emails, invalid = parse_emails(data.get("emails", ""))
    if invalid:
        raise ComposeError("These addresses aren't valid: " + ", ".join(invalid[:10]))
    roles = data.get("roles") or []
    all_users = bool(data.get("all_users"))
    people = resolve_recipients(emails, roles, all_users)
    if not people:
        raise ComposeError("Choose at least one recipient.")
    if len(people) > MAX_RECIPIENTS:
        raise ComposeError(f"One email can go to at most {MAX_RECIPIENTS:,} people.")

    with transaction.atomic():
        message = AdminEmail.objects.create(
            subject=data["subject"], heading=data.get("heading", ""),
            body=data["body"], cta_label=data.get("cta_label", ""),
            cta_url=data.get("cta_url", ""), reply_to=data.get("reply_to", ""),
            audience={"emails": emails, "roles": roles, "all_users": all_users},
            sent_by=sender,
        )
        AdminEmailRecipient.objects.bulk_create([
            AdminEmailRecipient(message=message, email=email, name=name, user=user)
            for email, name, user in people
        ])
        for f in files:
            AdminEmailAttachment.objects.create(
                message=message, file=f, original_filename=f.name[:255],
                content_type=_mimetype(f.name, getattr(f, "content_type", "")),
                size_bytes=f.size,
            )
    return message


def _attachments_of(message):
    out = []
    for a in message.attachments.all():
        with a.file.open("rb") as fh:
            out.append((a.original_filename, fh.read(), _mimetype(a.original_filename, a.content_type)))
    return out


def progress(message):
    counts = {s: 0 for s in AdminEmailRecipient.Status.values}
    for row in message.recipients.values("status"):
        counts[row["status"]] += 1
    total = sum(counts.values())
    remaining = counts["pending"] + counts["sending"]
    return {
        "id": message.id,
        "total": total,
        "sent": counts["sent"],
        "failed": counts["failed"],
        "pending": remaining,
        "done": remaining == 0,
    }


def _release_stale(message):
    cutoff = timezone.now() - STALE_CLAIM
    message.recipients.filter(
        status=AdminEmailRecipient.Status.SENDING, claimed_at__lt=cutoff,
    ).update(status=AdminEmailRecipient.Status.PENDING)


def send_batch(message, limit=BATCH_SIZE):
    """Send up to `limit` waiting recipients and report progress.

    Each row is claimed with a conditional update before it's sent, so two
    overlapping calls (a double-click, a second tab, the cron job) never email
    the same person twice.
    """
    _release_stale(message)
    ids = list(message.recipients.filter(status=AdminEmailRecipient.Status.PENDING)
               .values_list("id", flat=True)[:limit])
    if ids:
        attachments = _attachments_of(message)
        connection = get_connection(fail_silently=False)
        try:
            connection.open()
        except Exception as exc:
            # The server itself is unreachable: say so once, rather than
            # failing every recipient with the same error.
            logger.error("Admin email %s: could not connect: %s", message.id, exc)
            raise ComposeError(f"Couldn't connect to the mail server: {exc}") from exc
        try:
            for rid in ids:
                claimed = AdminEmailRecipient.objects.filter(
                    id=rid, status=AdminEmailRecipient.Status.PENDING,
                ).update(status=AdminEmailRecipient.Status.SENDING,
                         claimed_at=timezone.now())
                if not claimed:
                    continue
                row = AdminEmailRecipient.objects.get(id=rid)
                try:
                    build_message(
                        row.email, subject=message.subject, heading=message.heading,
                        body=message.body, cta_label=message.cta_label,
                        cta_url=message.cta_url, reply_to=message.reply_to,
                        attachments=attachments, name=row.name,
                        connection=connection,
                    ).send()
                except Exception as exc:
                    logger.error("Admin email %s to %s failed: %s",
                                 message.id, row.email, exc)
                    row.status = AdminEmailRecipient.Status.FAILED
                    row.error = str(exc)[:500]
                    row.save(update_fields=["status", "error"])
                else:
                    row.status = AdminEmailRecipient.Status.SENT
                    row.error = ""
                    row.sent_at = timezone.now()
                    row.save(update_fields=["status", "error", "sent_at"])
        finally:
            try:
                connection.close()
            except Exception:
                pass
    state = progress(message)
    if state["done"] and not message.finished_at:
        message.finished_at = timezone.now()
        message.save(update_fields=["finished_at"])
    return state


def retry_failed(message):
    message.recipients.filter(status=AdminEmailRecipient.Status.FAILED).update(
        status=AdminEmailRecipient.Status.PENDING, error="")
    message.finished_at = None
    message.save(update_fields=["finished_at"])
    return progress(message)


def send_test(sender, data, files=()):
    """The email exactly as recipients will get it, to the admin alone."""
    files = validate_attachments(files)
    attachments = [(f.name, f.read(), _mimetype(f.name, getattr(f, "content_type", "")))
                   for f in files]
    build_message(
        sender.email, subject=f"[TEST] {data['subject']}",
        heading=data.get("heading", ""), body=data["body"],
        cta_label=data.get("cta_label", ""), cta_url=data.get("cta_url", ""),
        reply_to=data.get("reply_to", ""), attachments=attachments,
        name=sender.full_name or "",
    ).send()
