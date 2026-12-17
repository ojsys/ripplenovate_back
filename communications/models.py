"""Emails an administrator writes and sends from inside the platform.

They go out through the same SMTP account and the same branded template as
every system email, so a message from the team looks like it came from the
company rather than from somebody's personal inbox.

Each send is stored with one row per recipient. That is what lets a large
send go out in small batches (a request on shared hosting can't run for
minutes), lets a closed tab pick up where it stopped, and leaves a record of
exactly who was sent what, and which addresses failed and why.
"""
from django.conf import settings
from django.db import models

from accounts.uploads import _path


def attachment_path(instance, filename):
    return _path("email-attachments", filename)


class AdminEmail(models.Model):
    subject = models.CharField(max_length=200)
    # The large title inside the email. Falls back to the subject when blank.
    heading = models.CharField(max_length=200, blank=True)
    # Plain text. A blank line starts a new paragraph; `{name}` becomes each
    # recipient's first name.
    body = models.TextField()
    cta_label = models.CharField("Button text", max_length=60, blank=True)
    cta_url = models.URLField("Button link", max_length=500, blank=True)
    reply_to = models.EmailField(blank=True)
    # Who it was addressed to, as chosen: {"emails": [...], "roles": [...],
    # "all_users": bool}. The resolved list is the recipient rows.
    audience = models.JSONField(default=dict, blank=True)
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name="admin_emails_sent",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "sent email"

    def __str__(self):
        return f"{self.subject} ({self.created_at:%d %b %Y})"

    @property
    def display_heading(self):
        return self.heading or self.subject


class AdminEmailRecipient(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Waiting"
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    message = models.ForeignKey(
        AdminEmail, on_delete=models.CASCADE, related_name="recipients")
    email = models.EmailField()
    name = models.CharField(max_length=150, blank=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    status = models.CharField(max_length=10, choices=Status.choices,
                              default=Status.PENDING)
    error = models.CharField(max_length=500, blank=True)
    # When this row was last picked up. A row stuck at "sending" well after
    # this is one whose request died mid-send, and can be tried again.
    claimed_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["message", "email"],
                                    name="one_row_per_recipient_per_email"),
        ]

    def __str__(self):
        return f"{self.email} · {self.status}"


class AdminEmailAttachment(models.Model):
    message = models.ForeignKey(
        AdminEmail, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(upload_to=attachment_path)
    original_filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120, blank=True)
    size_bytes = models.PositiveIntegerField(default=0)

    def __str__(self):
        return self.original_filename
