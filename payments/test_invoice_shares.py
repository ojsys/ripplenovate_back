"""Sending a quote's invoice to the organisation that pays it.

The client, the project's delivery lead or its business developer enters the
payer's email; the payer gets the invoice as a PDF plus a link they can pay from
without an account. These tests pin down both halves: who may send one, and
that the payer really does need nothing but the link.
"""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from catalog.models import ProductLine
from payments import invoice_pdf, paystack
from payments.models import InvoiceShare, Payment
from projects.models import Project

User = get_user_model()


def as_user(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


@override_settings(PAYSTACK_CURRENCY="USD", PAYSTACK_SECRET_KEY="sk_test_paystack",
                   STRIPE_SECRET_KEY="", FRONTEND_URL="https://app.example")
class InvoiceShareTests(TestCase):
    def setUp(self):
        self.line = ProductLine.objects.get(slug="design-creative")
        self.client_user = User.objects.create_user(
            "agency@acme.io", "x", role=User.Role.CLIENT)
        self.lead = User.objects.create_user(
            "lead@ril.team", "x", role=User.Role.DELIVERY_LEAD)
        self.other_lead = User.objects.create_user(
            "other@ril.team", "x", role=User.Role.DELIVERY_LEAD)
        self.bd = User.objects.create_user(
            "bd@ril.team", "x", role=User.Role.BUSINESS_DEV)
        self.expert = User.objects.create_user(
            "ex@ril.team", "x", role=User.Role.EXPERT)
        self.project = Project.objects.create(
            title="Brand refresh", client=self.client_user, company="Acme Agency",
            category="Brand identity", description="Confidential brief",
            product_line=self.line, lead=self.lead, business_developer=self.bd,
            stage=Project.Stage.QUOTED, quote_usd=1000)
        self.project.experts.add(self.expert)

    def send(self, user, **body):
        body.setdefault("email", "ap@payer.com")
        return as_user(user).post(
            f"/api/projects/{self.project.id}/invoice/shares", body, format="json")

    # --- who may send -------------------------------------------------------

    def test_client_lead_and_business_developer_can_send(self):
        for i, user in enumerate([self.client_user, self.lead, self.bd]):
            with self.subTest(user=user.email):
                r = self.send(user, email=f"payer{i}@corp.com")
                self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(self.project.invoice_shares.count(), 3)

    def test_expert_and_unrelated_lead_cannot_send(self):
        self.assertEqual(self.send(self.expert).status_code, 403)
        self.assertEqual(self.send(self.other_lead).status_code, 403)
        self.assertFalse(InvoiceShare.objects.exists())

    def test_only_a_quoted_unpaid_invoice_can_be_sent(self):
        self.project.stage = Project.Stage.SUBMITTED
        self.project.save()
        self.assertEqual(self.send(self.client_user).status_code, 400)
        self.project.stage = Project.Stage.PAID
        self.project.save()
        self.assertEqual(self.send(self.client_user).status_code, 400)

    def test_it_is_optional(self):
        """A project with no share pays exactly as before."""
        r = as_user(self.client_user).get(
            f"/api/projects/{self.project.id}/invoice/shares")
        self.assertEqual(r.data, {"can_share": True, "shares": []})
        r = as_user(self.expert).get(
            f"/api/projects/{self.project.id}/invoice/shares")
        self.assertEqual(r.data["can_share"], False)

    # --- the email ----------------------------------------------------------

    def test_payer_gets_pdf_and_a_public_link(self):
        self.send(self.lead, name="Payer Corp Finance", note="PO #4411")
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ["ap@payer.com"])
        share = InvoiceShare.objects.get()
        self.assertIn(f"https://app.example/invoice/{share.token}", msg.body)
        (name, content, mimetype), = msg.attachments
        self.assertEqual(name, f"Invoice-{self.project.code}.pdf")
        self.assertEqual(mimetype, "application/pdf")
        self.assertTrue(content.startswith(b"%PDF"))
        self.assertIn("lead@ril.team", msg.reply_to)

    def test_sending_twice_to_one_address_reuses_the_link(self):
        self.send(self.client_user)
        first = InvoiceShare.objects.get()
        first.last_sent_at = first.last_sent_at.replace(year=2020)
        first.save()
        self.send(self.client_user, email="AP@payer.com")
        self.assertEqual(InvoiceShare.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 2)

    def test_resend_has_a_cooldown(self):
        self.send(self.client_user)
        share = InvoiceShare.objects.get()
        r = as_user(self.client_user).post(f"/api/invoice-shares/{share.id}/resend")
        self.assertEqual(r.status_code, 400)

    def test_revoked_link_stops_working(self):
        self.send(self.client_user)
        share = InvoiceShare.objects.get()
        as_user(self.client_user).post(f"/api/invoice-shares/{share.id}/revoke")
        r = APIClient().get(f"/api/public/invoices/{share.token}")
        self.assertEqual(r.status_code, 404)

    def test_pdf_renders_awkward_text(self):
        self.project.title = "Résumé “launch” — phase 2 ₦"
        body = invoice_pdf.render(self.project)
        self.assertTrue(body.startswith(b"%PDF"))

    # --- the payer's side: no sign-in at all -----------------------------------

    def test_payer_sees_the_invoice_without_logging_in(self):
        self.send(self.client_user)
        share = InvoiceShare.objects.get()
        anon = APIClient()
        r = anon.get(f"/api/public/invoices/{share.token}")
        self.assertEqual(r.status_code, 200)
        total = paystack.quote_breakdown(self.project)["total_usd"]
        self.assertEqual(r.data["total_usd"], str(total))
        self.assertTrue(r.data["is_payable"])
        self.assertEqual(r.data["on_behalf_of"], "Acme Agency")
        # The brief itself is not the payer's business.
        self.assertNotIn("description", r.data)
        pdf = anon.get(f"/api/public/invoices/{share.token}/pdf")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf["Content-Type"], "application/pdf")

    def test_a_stale_token_in_the_browser_does_not_block_the_payer(self):
        self.send(self.client_user)
        share = InvoiceShare.objects.get()
        anon = APIClient()
        anon.credentials(HTTP_AUTHORIZATION="Bearer not-a-real-jwt")
        r = anon.get(f"/api/public/invoices/{share.token}")
        self.assertEqual(r.status_code, 200)

    def test_unknown_token_is_404(self):
        r = APIClient().get("/api/public/invoices/nope")
        self.assertEqual(r.status_code, 404)

    def _fake_paystack(self, url, headers=None, json=None, timeout=None):
        class R:
            ok = True

            def json(self_inner):
                return {"status": True, "data": {
                    "access_code": "ac_1", "authorization_url": "https://pay"}}

        self.paystack_payload = json
        return R()

    def test_payer_can_pay_and_the_project_moves_to_paid(self):
        self.send(self.client_user, name="Payer Corp")
        share = InvoiceShare.objects.get()
        anon = APIClient()
        with patch("payments.paystack.requests.post", side_effect=self._fake_paystack):
            r = anon.post(f"/api/public/invoices/{share.token}/pay")
        self.assertEqual(r.status_code, 200, r.data)
        # Charged to the payer's address, at the server's price.
        self.assertEqual(self.paystack_payload["email"], "ap@payer.com")
        payment = Payment.objects.get()
        self.assertEqual(payment.invoice_share, share)
        self.assertEqual(payment.usd_total,
                         paystack.quote_breakdown(self.project)["total_usd"])

        mail.outbox.clear()
        paystack._mark_paid(payment, {"status": "success"})
        self.project.refresh_from_db()
        self.assertEqual(self.project.stage, Project.Stage.PAID)
        self.assertTrue(self.project.activity.filter(
            text__icontains="shared invoice link").exists())
        # The payer gets a receipt.
        self.assertIn("ap@payer.com", [m.to[0] for m in mail.outbox])

        r = anon.get(f"/api/public/invoices/{share.token}")
        self.assertTrue(r.data["is_paid"])
        self.assertEqual(r.data["paid_reference"], payment.reference)
        # And it can't be paid twice through the link.
        r = anon.post(f"/api/public/invoices/{share.token}/pay")
        self.assertEqual(r.status_code, 400)

    def test_verify_is_scoped_to_the_links_own_payments(self):
        self.send(self.client_user)
        share = InvoiceShare.objects.get()
        Payment.objects.create(
            project=self.project, reference="RIL-OTHER", amount_subunit=1,
            usd_total=Decimal("1"), currency="USD")
        r = APIClient().get(f"/api/public/invoices/{share.token}/verify/RIL-OTHER")
        self.assertEqual(r.status_code, 404)


@override_settings(PAYSTACK_CURRENCY="USD", FRONTEND_URL="https://app.example")
class InvoiceEmailFailureTests(TestCase):
    """A refused email must be reported, never shown as 'sent'."""

    def setUp(self):
        line = ProductLine.objects.get(slug="design-creative")
        self.client_user = User.objects.create_user(
            "c@acme.io", "x", role=User.Role.CLIENT)
        self.project = Project.objects.create(
            title="Brand refresh", client=self.client_user, category="Brand identity",
            description="…", product_line=line, stage=Project.Stage.QUOTED,
            quote_usd=1000)

    def test_smtp_failure_is_reported_and_nothing_is_recorded(self):
        with patch("ripple.mailer.EmailMultiAlternatives.send",
                   side_effect=OSError("Connection refused")):
            r = as_user(self.client_user).post(
                f"/api/projects/{self.project.id}/invoice/shares",
                {"email": "ap@payer.com"}, format="json")
        self.assertEqual(r.status_code, 502)
        self.assertIn("Connection refused", r.data["detail"])
        self.assertFalse(InvoiceShare.objects.exists())
        self.assertFalse(self.project.activity.filter(
            text__icontains="Sent the invoice").exists())

    def test_failed_resend_keeps_the_previous_sent_time(self):
        as_user(self.client_user).post(
            f"/api/projects/{self.project.id}/invoice/shares",
            {"email": "ap@payer.com"}, format="json")
        share = InvoiceShare.objects.get()
        share.last_sent_at = share.last_sent_at.replace(year=2020)
        share.save()
        with patch("ripple.mailer.EmailMultiAlternatives.send",
                   side_effect=OSError("Timed out")):
            r = as_user(self.client_user).post(
                f"/api/invoice-shares/{share.id}/resend")
        self.assertEqual(r.status_code, 502)
        share.refresh_from_db()
        self.assertEqual(share.last_sent_at.year, 2020)


@override_settings(PAYSTACK_CURRENCY="USD", FRONTEND_URL="https://app.example")
class EmailTestToolTests(TestCase):
    def setUp(self):
        line = ProductLine.objects.get(slug="design-creative")
        self.admin = User.objects.create_superuser("boss@ril.team", "x")
        self.lead = User.objects.create_user(
            "l@ril.team", "x", role=User.Role.DELIVERY_LEAD)
        client_user = User.objects.create_user("c2@acme.io", "x", role=User.Role.CLIENT)
        self.project = Project.objects.create(
            title="Site", client=client_user, category="Web", description="…",
            product_line=line, stage=Project.Stage.QUOTED, quote_usd=500)

    def test_only_admins(self):
        r = as_user(self.lead).get("/api/admin/email-test")
        self.assertEqual(r.status_code, 403)

    def test_config_never_includes_the_password(self):
        with override_settings(EMAIL_HOST_PASSWORD="hunter2"):
            r = as_user(self.admin).get("/api/admin/email-test")
        self.assertNotIn("hunter2", str(r.data))
        self.assertTrue(r.data["config"]["password_set"])

    def test_basic_and_invoice_tests_send(self):
        r = as_user(self.admin).post("/api/admin/email-test",
                                     {"to": "me@x.com"}, format="json")
        self.assertTrue(r.data["ok"], r.data)
        r = as_user(self.admin).post("/api/admin/email-test",
                                     {"to": "me@x.com", "kind": "invoice"}, format="json")
        self.assertTrue(r.data["ok"], r.data)
        self.assertEqual(len(mail.outbox), 2)
        invoice = mail.outbox[1]
        self.assertTrue(invoice.subject.startswith("[TEST]"))
        self.assertEqual(invoice.attachments[0][2], "application/pdf")
        self.assertFalse(InvoiceShare.objects.exists())

    def test_failure_reports_the_server_error(self):
        with patch("ripple.mailer.EmailMultiAlternatives.send",
                   side_effect=OSError("535 Authentication failed")):
            r = as_user(self.admin).post("/api/admin/email-test",
                                         {"to": "me@x.com"}, format="json")
        self.assertFalse(r.data["ok"])
        self.assertIn("535 Authentication failed", r.data["detail"])

    def test_port_465_without_ssl_is_flagged(self):
        from ripple import email_check
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
                               EMAIL_HOST="mail.x.com", EMAIL_PORT=465,
                               EMAIL_USE_TLS=True, EMAIL_USE_SSL=False):
            notes = email_check.warnings_for(email_check.config_summary())
        self.assertTrue(any("465" in n for n in notes))
