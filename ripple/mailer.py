"""Shared branded email sender used across the app.

Sends a multipart (HTML + plain-text) email with a consistent Ripple look.
All sends are guarded so a mail failure never breaks the request that triggered
it — errors are logged instead.
"""
import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils.html import escape

logger = logging.getLogger("ripple")


def tagline():
    try:
        from accounts.models import SiteSettings

        return SiteSettings.load().tagline
    except Exception:
        return "Work Globally · Thrive Locally"


def logo_url():
    """The company logo, served from the website so emails can show it.

    Override with EMAIL_LOGO_URL. Mail clients that block images show the
    brand name beside it regardless, so nothing depends on it loading.
    """
    explicit = getattr(settings, "EMAIL_LOGO_URL", "")
    if explicit:
        return explicit
    return f"{settings.FRONTEND_URL.rstrip('/')}/icon-192.png"


def render_brand_email(heading, paragraphs, cta=None):
    """The branded email as (text, html), ready to send or preview.

    Values are escaped for the HTML part only, and single line breaks inside a
    paragraph are kept. The plain-text part gets the raw text: escaping it too
    used to turn "Don't" into "Don&#x27;t" for anyone reading plain text.
    """
    brand = brand_name()
    raw_cta = None
    html_cta = None
    if cta:
        label, url = cta
        raw_cta = {"label": label, "url": url}
        html_cta = {"label": escape(label), "url": escape(url)}
    text_content = render_to_string("emails/brand_email.txt", {
        "brand": brand, "tagline": tagline(), "heading": heading,
        "paragraphs": list(paragraphs), "cta": raw_cta,
    })
    html_content = render_to_string("emails/brand_email.html", {
        "brand": escape(brand),
        "tagline": escape(tagline()),
        "logo_url": escape(logo_url()),
        "heading": escape(heading),
        "paragraphs": [escape(p).replace("\n", "<br>") for p in paragraphs],
        "cta": html_cta,
    })
    return text_content, html_content


def brand_name():
    try:
        from accounts.models import SiteSettings

        return SiteSettings.load().brand_name
    except Exception:
        return "Ripple Innovation Labs"


def _store_in_app(subject, recipients, paragraphs, cta):
    """Mirror an outgoing email into each recipient's notification bell.

    Done here rather than at the ~25 call sites on purpose: the two channels
    then share one recipient list by construction, so it is not possible to
    add a notification that emails somebody without also reaching their bell.
    A test asserts the parity; this is what makes it true.

    Silently skips addresses with no account — an invitation goes to somebody
    who doesn't exist here yet, and there is nowhere to put a bell for them.
    """
    try:
        from accounts.models import Notification, User

        body = next((p for p in paragraphs if p), "")
        url = ""
        if cta:
            _, link = cta
            # Store the path, not the absolute URL: the bell links within the
            # app, and FRONTEND_URL differs between environments.
            url = link.replace(settings.FRONTEND_URL.rstrip("/"), "", 1) or "/"
        rows = [
            Notification(user=user, title=subject, body=body, url=url)
            for user in User.objects.filter(email__in=recipients, is_active=True)
        ]
        if rows:
            Notification.objects.bulk_create(rows)
    except Exception as exc:  # never let the bell break the email
        logger.error("In-app notification failed (%s): %s", subject, exc)


def send_brand_email(subject, to, heading, paragraphs, cta=None,
                     fail_silently=True, notify=True, attachments=None,
                     reply_to=None):
    """`to` may be a single address or an iterable. `cta` is an optional (label, url).

    `attachments` is a list of (filename, bytes, mimetype) — an invoice PDF,
    say. `reply_to` is a list of addresses, so a payer answering an invoice
    reaches the people who sent it rather than a no-reply box.

    `notify=False` for mail that has no in-app counterpart — verifying an
    address, resetting a password, inviting somebody who has no account yet.
    A bell entry saying "confirm your email" is meaningless to someone already
    signed in, and there is nobody to show one to before they are.
    """
    recipients = [to] if isinstance(to, str) else list(to or [])
    recipients = sorted({e for e in recipients if e})
    if not recipients:
        return

    if notify:
        _store_in_app(subject, recipients, paragraphs, cta)

    text_content, html_content = render_brand_email(heading, paragraphs, cta)

    # One message per recipient, never one message addressed to all of them.
    # A shared To: header shows every client, expert and lead each other's
    # address — a disclosure nobody agreed to, and the kind that can't be taken
    # back once sent. One failure doesn't stop the rest.
    for recipient in recipients:
        try:
            msg = EmailMultiAlternatives(
                subject, text_content, settings.DEFAULT_FROM_EMAIL, [recipient],
                reply_to=reply_to or None,
            )
            msg.attach_alternative(html_content, "text/html")
            for filename, content, mimetype in attachments or ():
                msg.attach(filename, content, mimetype)
            msg.send()
        except Exception as exc:  # never let email break the request
            logger.error("Email send failed (%s -> %s): %s", subject, recipient, exc)
            if not fail_silently:
                raise
