from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from communications import service
from communications.models import AdminEmail, AdminEmailRecipient
from ripple.mailer import render_brand_email

User = get_user_model()


def as_user(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


BASE = {"subject": "Platform update", "body": "Hi {name},\n\nWe've shipped it.\nLine two."}


@override_settings(FRONTEND_URL="https://app.example")
class AdminEmailTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("boss@ril.team", "x")
        self.lead = User.objects.create_user("lead@ril.team", "x", role=User.Role.DELIVERY_LEAD)
        self.c1 = User.objects.create_user("ada@acme.io", "x", role=User.Role.CLIENT,
                                           full_name="Ada Lovelace")
        self.c2 = User.objects.create_user("bo@acme.io", "x", role=User.Role.CLIENT)
        self.inactive = User.objects.create_user("gone@acme.io", "x", role=User.Role.CLIENT,
                                                 is_active=False)
        self.ex = User.objects.create_user("ex@ril.team", "x", role=User.Role.EXPERT)
        self.api = as_user(self.admin)

    def create(self, **extra):
        return self.api.post("/api/admin/emails", {**BASE, **extra}, format="json")

    def send_all(self, pk):
        while True:
            r = self.api.post(f"/api/admin/emails/{pk}/send")
            if r.data.get("done"):
                return r

    def test_admins_only(self):
        for path in ["/api/admin/emails", "/api/admin/emails/audience"]:
            self.assertEqual(as_user(self.lead).get(path).status_code, 403)
        r = as_user(self.lead).post("/api/admin/emails", {**BASE, "emails": "x@y.com"},
                                    format="json")
        self.assertEqual(r.status_code, 403)

    def test_send_to_a_role_and_typed_addresses_personalised(self):
        r = self.create(roles=["client"], emails="outside@partner.org, ADA@acme.io")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["total"], 3)  # Ada once, Bo, outsider; inactive left out
        r = self.send_all(r.data["id"])
        self.assertEqual((r.data["sent"], r.data["failed"]), (3, 0))
        self.assertEqual(sorted(m.to[0] for m in mail.outbox),
                         ["ada@acme.io", "bo@acme.io", "outside@partner.org"])
        # One recipient per message, never a shared To: line.
        self.assertTrue(all(len(m.to) == 1 for m in mail.outbox))
        ada = next(m for m in mail.outbox if m.to == ["ada@acme.io"])
        html = ada.alternatives[0][0]
        self.assertIn("Hi Ada,", ada.body)
        self.assertIn("We've shipped it.", ada.body)  # no &#x27; in plain text
        self.assertIn("Line two", html)
        self.assertIn("<br>", html)
        self.assertIn("https://app.example/icon-192.png", html)
        bo = next(m for m in mail.outbox if m.to == ["bo@acme.io"])
        self.assertIn("Hi there,", bo.body)
        self.assertIsNotNone(AdminEmail.objects.get().finished_at)

    def test_all_users(self):
        r = self.create(all_users=True)
        # admin, lead, two clients, expert; not the inactive one
        self.assertEqual(r.data["total"], 5)

    def test_validation(self):
        self.assertEqual(self.create().status_code, 400)  # nobody chosen
        r = self.create(emails="not-an-email, ok@x.com")
        self.assertIn("not-an-email", r.data["detail"])
        r = self.create(emails="ok@x.com", cta_label="Open")
        self.assertEqual(r.status_code, 400)
        r = self.create(emails="ok@x.com", cta_label="Open", cta_url="javascript:alert(1)")
        self.assertEqual(r.status_code, 400)

    def test_html_in_the_message_is_escaped(self):
        self.create(emails="ok@x.com", body="<script>alert(1)</script>")
        self.send_all(AdminEmail.objects.get().id)
        html = mail.outbox[0].alternatives[0][0]
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_attachments_and_reply_to(self):
        f = SimpleUploadedFile("Brochure.pdf", b"%PDF-1.4 test", content_type="application/pdf")
        r = self.api.post("/api/admin/emails", {
            **BASE, "emails": "ok@x.com", "roles": '["expert"]',
            "reply_to": "team@ril.team", "files": [f]}, format="multipart")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["total"], 2)
        self.send_all(r.data["id"])
        msg = mail.outbox[0]
        self.assertEqual(msg.attachments[0][0], "Brochure.pdf")
        self.assertEqual(msg.reply_to, ["team@ril.team"])

    def test_disallowed_attachment_type(self):
        f = SimpleUploadedFile("run.exe", b"MZ")
        r = self.api.post("/api/admin/emails", {**BASE, "emails": "ok@x.com", "files": [f]},
                          format="multipart")
        self.assertEqual(r.status_code, 400)

    def test_batches_and_no_double_send(self):
        for i in range(25):
            User.objects.create_user(f"c{i}@acme.io", "x", role=User.Role.CLIENT)
        pk = self.create(roles=["client"]).data["id"]
        first = self.api.post(f"/api/admin/emails/{pk}/send").data
        self.assertEqual(first["sent"], service.BATCH_SIZE)
        self.assertFalse(first["done"])
        self.send_all(pk)
        self.send_all(pk)  # extra calls send nothing more
        self.assertEqual(len(mail.outbox), 27)

    def test_failures_are_recorded_and_retryable(self):
        pk = self.create(emails="a@x.com, b@x.com").data["id"]
        original = service.EmailMultiAlternatives.send

        def flaky(msg, *a, **k):
            if msg.to == ["b@x.com"]:
                raise OSError("550 Mailbox unavailable")
            return original(msg, *a, **k)

        with patch.object(service.EmailMultiAlternatives, "send", flaky):
            r = self.send_all(pk)
        self.assertEqual((r.data["sent"], r.data["failed"]), (1, 1))
        detail = self.api.get(f"/api/admin/emails/{pk}").data
        failed = [x for x in detail["recipients"] if x["status"] == "failed"]
        self.assertIn("550", failed[0]["error"])
        self.api.post(f"/api/admin/emails/{pk}/retry")
        r = self.send_all(pk)
        self.assertEqual((r.data["sent"], r.data["failed"]), (2, 0))

    def test_unreachable_server_fails_once_not_per_recipient(self):
        pk = self.create(emails="a@x.com").data["id"]
        with patch("django.core.mail.backends.locmem.EmailBackend.open",
                   side_effect=OSError("Connection refused"), create=True):
            r = self.api.post(f"/api/admin/emails/{pk}/send")
        self.assertEqual(r.status_code, 502)
        self.assertIn("Connection refused", r.data["detail"])
        self.assertEqual(AdminEmailRecipient.objects.get().status, "pending")

    def test_preview_and_test_send(self):
        r = self.api.post("/api/admin/emails/preview", {**BASE, "roles": ["client"]},
                          format="json")
        self.assertEqual(r.data["recipient_count"], 2)
        self.assertIn("Platform update", r.data["html"])
        r = self.api.post("/api/admin/emails/test", BASE, format="json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(mail.outbox[0].to, ["boss@ril.team"])
        self.assertTrue(mail.outbox[0].subject.startswith("[TEST]"))
        self.assertFalse(AdminEmail.objects.exists())

    def test_existing_system_emails_keep_rendering(self):
        text, html = render_brand_email("Don't panic", ["It's fine & good"], ("Go", "https://x.y"))
        self.assertIn("Don't panic", text)
        self.assertIn("It's fine & good", text)
        self.assertIn("It&#x27;s fine &amp; good", html)
