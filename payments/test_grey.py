"""Grey: international bank-transfer collections and payouts outside Paystack.

What these pin down:

* The API keys an admin saves are encrypted at rest, never shown back, and
  fall back to .env only when nothing has been saved.
* A webhook is acted on only with a valid signature. It's a public URL that
  can mark invoices paid.
* A deposit marks an invoice paid only when that's certain: it quotes the
  invoice's reference, or it's the only open transfer for exactly that amount.
  Anything else waits for an admin.
* A Grey payout is sent once (our reference is Grey's idempotency key), and
  is only Paid when Grey says it landed.
* Paystack collections and payouts behave exactly as before.
"""
import hashlib
import hmac
import json
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from catalog.models import ProductLine
from payments import earnings as earnings_service
from payments import gateways, grey, grey_corridors, secret_box
from payments.models import (
    GreyInflow,
    GreyReceivingAccount,
    GreySettings,
    Payment,
    Withdrawal,
)
from projects.models import Project

User = get_user_model()

WEBHOOK_SECRET = "whsec_grey_test"
SECRET_KEY = "gbsk_test_abcdefgh12345678"

NO_ENV = dict(GREY_SECRET_KEY="", GREY_PUBLIC_KEY="", GREY_WEBHOOK_SECRET="",
              GREY_ENVIRONMENT="sandbox")


def as_user(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def sign(body, secret=WEBHOOK_SECRET):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body if body is not None else {}

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        return self._body


def configure(collections=True, payouts=True, auto_match=True, fee="0", accounts=("USD",)):
    row = GreySettings.load()
    row.enabled = True
    row.environment = "sandbox"
    row.public_key = "gbpk_test"
    row.secret_key = SECRET_KEY
    row.webhook_secret = WEBHOOK_SECRET
    row.collections_enabled = collections
    row.payouts_enabled = payouts
    row.auto_match_inflows = auto_match
    row.collection_fee_percent = Decimal(fee)
    row.save()
    for currency in accounts:
        GreyReceivingAccount.objects.create(
            settings=row, currency=currency, account_name="Ripple Innovation Labs",
            bank_name="Grey Partner Bank", account_number="9876543210",
            routing_number="026073150")
    return row


@override_settings(**NO_ENV)
class SecretStorageTests(TestCase):
    def test_secrets_are_encrypted_at_rest_and_round_trip(self):
        row = configure()
        stored = GreySettings.objects.values_list(
            "secret_key_encrypted", "webhook_secret_encrypted").get(pk=1)
        self.assertNotIn(SECRET_KEY, stored[0])
        self.assertNotIn(WEBHOOK_SECRET, stored[1])
        row.refresh_from_db()
        self.assertEqual(row.secret_key, SECRET_KEY)
        self.assertEqual(row.webhook_secret, WEBHOOK_SECRET)

    def test_a_secret_encrypted_under_another_key_reads_as_blank(self):
        token = secret_box.encrypt("gbsk_live_x")
        with override_settings(PROVIDER_CONFIG_KEY="a-different-key"):
            self.assertEqual(secret_box.decrypt(token), "")

    def test_mask_shows_only_the_tail(self):
        self.assertEqual(secret_box.mask("gbsk_abcdef123456"), "gbsk_••••••3456")

    def test_no_row_uses_env_keys_but_switches_nothing_on(self):
        with override_settings(GREY_SECRET_KEY="gbsk_env"):
            cfg = grey.config()
        self.assertEqual(cfg.secret_key, "gbsk_env")
        self.assertFalse(cfg.enabled)
        self.assertFalse(cfg.payouts_ready)
        self.assertFalse(cfg.collections_ready)

    def test_saved_keys_win_over_env(self):
        configure()
        with override_settings(GREY_SECRET_KEY="gbsk_env"):
            self.assertEqual(grey.config().secret_key, SECRET_KEY)

    def test_environment_picks_the_host(self):
        row = configure()
        self.assertEqual(grey.config().base_url, "https://businessapi-sandbox.grey.co")
        row.environment = "production"
        row.save()
        self.assertEqual(grey.config().base_url, "https://businessapi.grey.co")


@override_settings(**NO_ENV)
class AdminTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("root@ril.team", "x")
        self.client.force_login(self.admin)

    def url(self):
        return f"/admin/payments/greysettings/{GreySettings.load().pk}/change/"

    def post(self, **fields):
        data = {
            "enabled": "on", "environment": "sandbox", "public_key": "gbpk_test",
            "secret_key": "", "webhook_secret": "", "collection_fee_percent": "0",
            "auto_match_inflows": "on",
            "receiving_accounts-TOTAL_FORMS": "0", "receiving_accounts-INITIAL_FORMS": "0",
            "receiving_accounts-MIN_NUM_FORMS": "0", "receiving_accounts-MAX_NUM_FORMS": "1000",
        }
        data.update(fields)
        return self.client.post(self.url(), data)

    def test_an_admin_saves_keys_and_they_are_never_shown_again(self):
        response = self.post(secret_key=SECRET_KEY, webhook_secret=WEBHOOK_SECRET)
        self.assertEqual(response.status_code, 302, getattr(response, "context", None)
                         and response.context["adminform"].form.errors)
        row = GreySettings.objects.get(pk=1)
        self.assertEqual(row.secret_key, SECRET_KEY)
        page = self.client.get(self.url()).content.decode()
        self.assertNotIn(SECRET_KEY, page)
        self.assertNotIn(WEBHOOK_SECRET, page)
        self.assertIn(secret_box.mask(SECRET_KEY), page)

    def test_a_blank_secret_keeps_the_saved_one(self):
        self.post(secret_key=SECRET_KEY)
        self.post(secret_key="")
        self.assertEqual(GreySettings.objects.get(pk=1).secret_key, SECRET_KEY)

    def test_a_public_key_in_the_secret_box_is_refused(self):
        response = self.post(secret_key="gbpk_oops")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(GreySettings.objects.get(pk=1).secret_key)

    def test_cannot_switch_on_without_a_secret(self):
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(GreySettings.objects.get(pk=1).enabled)

    def test_test_connection_calls_balances(self):
        self.post(secret_key=SECRET_KEY)
        reply = FakeResponse(200, {"status": "success", "data": {"balances": [
            {"currency": "USD", "available_balance": 1250.5, "pending_balance": 0}]}})
        with mock.patch.object(grey.requests, "request", return_value=reply) as call:
            self.post(_test_connection="1")
        self.assertTrue(call.call_args.args[1].endswith("/v1/balances"))
        self.assertEqual(call.call_args.kwargs["headers"]["Authorization"],
                         f"Bearer {SECRET_KEY}")
        row = GreySettings.objects.get(pk=1)
        self.assertTrue(row.last_check_ok)
        self.assertIn("USD 1,250.50", row.last_check_message)

    def test_status_says_why_bank_transfer_is_hidden(self):
        self.post(secret_key=SECRET_KEY, collections_enabled="on")
        page = self.client.get(self.url()).content.decode()
        self.assertIn("Bank transfer on invoices: hidden", page)
        self.assertIn("add an active receiving account", page)
        self.assertIn("save a webhook secret", page)

    def test_status_says_live_when_complete(self):
        configure()
        page = self.client.get(self.url()).content.decode()
        self.assertIn("Bank transfer on invoices: live", page)
        self.assertIn("Payouts outside Nigeria: live", page)

    def test_staff_who_are_not_superusers_cannot_see_it(self):
        staff = User.objects.create_user("staff@ril.team", "x", is_staff=True)
        self.client.force_login(staff)
        self.assertIn(self.client.get(self.url()).status_code, (302, 403))


class ProjectMixin:
    def make_project(self, quote=1000, stage=Project.Stage.QUOTED, email="buyer@acme.io"):
        line = ProductLine.objects.get(slug="design-creative")
        buyer = User.objects.filter(email=email).first() or User.objects.create_user(
            email, "x", role=User.Role.CLIENT)
        return Project.objects.create(
            title="A brief", client=buyer, category="Brand identity", description="…",
            product_line=line, stage=stage, quote_usd=quote)


@override_settings(**NO_ENV, PAYSTACK_SECRET_KEY="sk_test_paystack",
                   PAYSTACK_CURRENCY="NGN", STRIPE_SECRET_KEY="")
class CollectionTests(ProjectMixin, TestCase):
    def setUp(self):
        configure(fee="1.0", accounts=("USD", "GBP"))
        self.project = self.make_project()

    def test_invoice_offers_card_and_bank_transfer(self):
        methods = gateways.payment_methods(self.project)
        self.assertEqual([m["id"] for m in methods], ["card", "grey"])
        self.assertEqual(methods[1]["currencies"], ["GBP", "USD"])

    def test_bank_transfer_is_hidden_until_switched_on(self):
        row = GreySettings.load()
        row.collections_enabled = False
        row.save()
        self.assertEqual([m["id"] for m in gateways.payment_methods(self.project)], ["card"])

    def test_bank_transfer_needs_the_webhook_secret(self):
        row = GreySettings.load()
        row.webhook_secret = ""
        row.save()
        self.assertFalse(grey.collections_ready())

    def test_starting_a_transfer_gives_reference_amount_and_account(self):
        response = as_user(self.project.client).post(
            f"/api/projects/{self.project.id}/pay/initialize",
            {"method": "grey", "currency": "USD"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data
        self.assertRegex(data["reference"], r"^RIL-[0-9A-F]{8}$")
        self.assertEqual(data["amount"], "1010.00")  # 1% transfer fee, not 1.5% card
        self.assertEqual(data["account"]["account_number"], "9876543210")
        payment = Payment.objects.get(reference=data["reference"])
        self.assertEqual(payment.gateway, "grey")
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.assertEqual(payment.amount_subunit, 101000)

    def test_coming_back_reuses_the_same_reference(self):
        first = grey.initialize(self.project, self.project.client, currency="USD")
        again = grey.initialize(self.project, self.project.client, currency="USD")
        self.assertEqual(first["reference"], again["reference"])
        self.assertEqual(Payment.objects.filter(gateway="grey").count(), 1)

    def test_a_repriced_quote_gets_fresh_instructions(self):
        first = grey.initialize(self.project, self.project.client, currency="USD")
        self.project.quote_usd = 2000
        self.project.save(update_fields=["quote_usd"])
        again = grey.initialize(self.project, self.project.client, currency="USD")
        self.assertNotEqual(first["reference"], again["reference"])
        self.assertEqual(again["amount"], "2020.00")
        self.assertEqual(Payment.objects.get(reference=first["reference"]).status,
                         Payment.Status.FAILED)

    def test_paying_in_sterling_converts_at_grey_rate_and_voids_the_dollar_one(self):
        usd = grey.initialize(self.project, self.project.client, currency="USD")
        rate = FakeResponse(200, {"status": "success", "data": {
            "source_destination_currency_rate": 0.79}})
        with mock.patch.object(grey.requests, "request", return_value=rate):
            gbp = grey.initialize(self.project, self.project.client, currency="GBP")
        self.assertEqual(gbp["currency"], "GBP")
        self.assertEqual(gbp["amount"], "797.90")  # 1010 × 0.79
        self.assertEqual(Payment.objects.get(reference=usd["reference"]).status,
                         Payment.Status.FAILED)

    def test_card_is_still_the_default_and_still_paystack(self):
        reply = mock.Mock(ok=True)
        reply.json.return_value = {"status": True, "data": {
            "access_code": "AC", "authorization_url": "https://paystack/x"}}
        with mock.patch("payments.paystack.requests.post", return_value=reply):
            response = as_user(self.project.client).post(
                f"/api/projects/{self.project.id}/pay/initialize")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["gateway"], "paystack")

    def test_invoice_payload_carries_methods_and_no_secrets(self):
        response = as_user(self.project.client).get(f"/api/projects/{self.project.id}/invoice")
        body = json.dumps(response.data, default=str)
        self.assertIn('"grey"', body)
        self.assertNotIn(SECRET_KEY, body)
        self.assertNotIn(WEBHOOK_SECRET, body)


@override_settings(**NO_ENV)
class InflowWebhookTests(ProjectMixin, TestCase):
    def setUp(self):
        cache.clear()
        configure()
        self.project = self.make_project()
        self.payment = Payment.objects.get(reference=grey.initialize(
            self.project, self.project.client, currency="USD")["reference"])

    def deliver(self, amount, extra=None, delivery="d-1", secret=WEBHOOK_SECRET, tx="txn-1"):
        event = {
            "event_type": "transaction.received", "transaction_id": tx,
            "transaction_reference": "GREY7F3K2MQ9", "business_id": "b",
            "amount": amount, "source_currency": "USD", "destination_currency": "USD",
            "status": "completed", "completed_at": "2026-12-20T10:31:12Z",
            "sender": {"name": "ACME CORP", "bank_name": "Bank of Example",
                       "country": "US"},
        }
        event.update(extra or {})
        body = json.dumps(event).encode()
        return self.client.post("/api/grey/webhook", data=body,
                                content_type="application/json",
                                HTTP_X_WEBHOOK_SIGNATURE=sign(body, secret),
                                HTTP_X_WEBHOOK_EVENT="transaction.received",
                                HTTP_X_WEBHOOK_DELIVERY_ID=delivery)

    def test_a_bad_signature_is_refused_and_nothing_recorded(self):
        response = self.deliver(1000, secret="wrong")
        self.assertEqual(response.status_code, 401)
        self.assertFalse(GreyInflow.objects.exists())

    def test_a_missing_signature_is_refused(self):
        response = self.client.post("/api/grey/webhook", data=b"{}",
                                    content_type="application/json")
        self.assertEqual(response.status_code, 401)

    def test_a_deposit_quoting_the_reference_marks_the_invoice_paid(self):
        response = self.deliver(1015, {"narration": f"Payment {self.payment.reference}"})
        self.assertEqual(response.status_code, 200)
        self.payment.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.SUCCESS)
        self.assertEqual(self.project.stage, Project.Stage.PAID)
        inflow = GreyInflow.objects.get()
        self.assertEqual(inflow.status, GreyInflow.Status.MATCHED)
        self.assertEqual(inflow.payment, self.payment)

    def test_the_only_transfer_for_exactly_that_amount_is_matched(self):
        self.deliver(1000)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.SUCCESS)

    def test_an_ambiguous_amount_waits_for_an_admin(self):
        other = self.make_project(email="other@acme.io")
        grey.initialize(other, other.client, currency="USD")
        self.deliver(1000)
        inflow = GreyInflow.objects.get()
        self.assertEqual(inflow.status, GreyInflow.Status.UNMATCHED)
        self.assertIsNotNone(inflow.suggested_payment)
        self.assertEqual(Payment.objects.filter(status=Payment.Status.SUCCESS).count(), 0)

    def test_a_short_deposit_is_suggested_but_not_applied(self):
        self.deliver(985)  # $15 wire charge taken on the way
        inflow = GreyInflow.objects.get()
        self.assertEqual(inflow.status, GreyInflow.Status.UNMATCHED)
        self.assertEqual(inflow.suggested_payment, self.payment)
        self.assertIn("short", inflow.match_note)

    def test_a_redelivery_is_recorded_once(self):
        self.deliver(1000, delivery="d-1")
        self.deliver(1000, delivery="d-2")  # new delivery id, same transaction
        self.assertEqual(GreyInflow.objects.count(), 1)

    def test_auto_match_can_be_switched_off(self):
        row = GreySettings.load()
        row.auto_match_inflows = False
        row.save()
        self.deliver(1000)
        self.assertEqual(GreyInflow.objects.get().status, GreyInflow.Status.UNMATCHED)

    def test_an_invoice_paid_by_card_meanwhile_is_not_collected_twice(self):
        self.project.stage = Project.Stage.PAID
        self.project.save(update_fields=["stage"])
        self.deliver(1000)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.PENDING)
        self.assertEqual(GreyInflow.objects.get().status, GreyInflow.Status.UNMATCHED)

    def test_an_admin_can_match_by_hand_once(self):
        row = GreySettings.load()
        row.auto_match_inflows = False
        row.save()
        self.deliver(985)
        inflow = GreyInflow.objects.get()
        admin = User.objects.create_superuser("root@ril.team", "x")
        grey.match(inflow, self.payment, actor=admin)
        self.project.refresh_from_db()
        self.assertEqual(self.project.stage, Project.Stage.PAID)
        other = self.make_project(email="other@acme.io")
        second = Payment.objects.get(reference=grey.initialize(
            other, other.client, currency="USD")["reference"])
        with self.assertRaises(grey.MatchError):
            grey.match(inflow, second, actor=admin)


@override_settings(**NO_ENV, PAYSTACK_TRANSFERS_ENABLED=True)
class PayoutTests(TestCase):
    BENEFICIARY = {"network_type": "MTN", "account_number": "0241234567",
                   "account_name": "Ama Mensah"}

    def setUp(self):
        cache.clear()
        configure()
        self.lead = User.objects.create_user(
            "lead@ril.team", "x", full_name="A Lead", role=User.Role.DELIVERY_LEAD)
        self.expert = User.objects.create_user(
            "ama@ril.dev", "x", full_name="Ama Mensah", role=User.Role.EXPERT)

    def save_account(self, **body):
        payload = {"rail": "grey", "grey_corridor": "GHS_mobile_money",
                   "grey_beneficiary": self.BENEFICIARY}
        payload.update(body)
        return as_user(self.expert).put("/api/payouts/account", payload, format="json")

    def grey_withdrawal(self):
        self.save_account()
        self.expert.refresh_from_db()
        with mock.patch.object(earnings_service, "summary",
                               return_value={"available_usd": Decimal("500")}):
            return earnings_service.request_withdrawal(self.expert, Decimal("200"))

    def test_corridor_catalogue_covers_ghana_mobile_money(self):
        corridor = grey_corridors.get("GHS_mobile_money")
        self.assertEqual(corridor["destination"], "mobile_money")
        names = {f["name"] for f in corridor["fields"]}
        self.assertTrue({"network_type", "account_number", "account_name"} <= names)

    def test_saving_an_international_account(self):
        response = self.save_account()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["rail"], "grey")
        self.assertTrue(response.data["is_complete"])
        self.expert.refresh_from_db()
        self.assertEqual(self.expert.grey_beneficiary["bank_country_code"], "GH")
        self.assertEqual(self.expert.grey_beneficiary["destination"], "mobile_money")

    def test_invalid_fields_come_back_by_name(self):
        response = self.save_account(grey_beneficiary={"network_type": "NOPE",
                                                       "account_number": "12"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("network_type", response.data["errors"])
        self.assertIn("account_number", response.data["errors"])
        self.assertIn("account_name", response.data["errors"])

    def test_conditional_fields_are_enforced(self):
        """BRL bank: first/last name are required only for individuals."""
        with self.assertRaises(grey_corridors.BeneficiaryError) as caught:
            grey_corridors.validate("BRL_bank_account", {
                "recipient_type": "individual", "bank_code": "001",
                "branch_code": "1234", "account_number": "123", "account_type": "C",
                "address": "Rua 1", "address_city": "SP", "document_number": "12345678901"})
        self.assertIn("first_name", caught.exception.errors)

    def test_not_offered_until_an_admin_turns_payouts_on(self):
        row = GreySettings.load()
        row.payouts_enabled = False
        row.save()
        self.assertEqual(self.save_account().status_code, 400)

    def test_a_withdrawal_snapshots_the_grey_account(self):
        w = self.grey_withdrawal()
        self.assertEqual(w.provider, "grey")
        self.assertEqual(w.payout_corridor, "GHS_mobile_money")
        self.assertEqual(w.destination_currency, "GHS")
        self.assertEqual(w.currency, "USD")
        self.assertEqual(w.amount_subunit, 20000)
        self.assertEqual(w.bank_account_number, "0241234567")

    def test_approving_sends_through_grey_with_our_reference(self):
        w = self.grey_withdrawal()
        reply = FakeResponse(200, {"status": "success", "data": {
            "id": "uuid-1", "reference": "FEPY1IY568P", "client_reference": w.reference,
            "status": "processing", "source_amount": 200, "destination_amount": 2950.4,
            "fee": 2}})
        with mock.patch.object(grey.requests, "request", return_value=reply) as call:
            earnings_service.settle(w, Withdrawal.Status.PAID, self.lead)
        sent = call.call_args.kwargs
        self.assertEqual(sent["json"]["reference"], w.reference)
        self.assertEqual(sent["headers"]["X-Idempotency-Key"], w.reference)
        self.assertEqual(sent["json"]["source_currency"], "USD")
        self.assertEqual(sent["json"]["destination_currency"], "GHS")
        self.assertEqual(sent["json"]["beneficiary"]["destination"], "mobile_money")
        w.refresh_from_db()
        self.assertEqual(w.status, Withdrawal.Status.PROCESSING)
        self.assertEqual(w.transfer_reference, "FEPY1IY568P")
        self.assertEqual(w.destination_amount, Decimal("2950.40"))

    def payout_event(self, w, event_type, status):
        body = json.dumps({
            "event_type": event_type, "transaction_id": "uuid-1",
            "transaction_reference": "FEPY1IY568P", "client_reference": w.reference,
            "amount": 200, "status": status, "transaction_type": "payout"}).encode()
        return self.client.post("/api/grey/webhook", data=body,
                                content_type="application/json",
                                HTTP_X_WEBHOOK_SIGNATURE=sign(body))

    def test_the_success_webhook_marks_it_paid(self):
        w = self.grey_withdrawal()
        w.status = Withdrawal.Status.PROCESSING
        w.save()
        self.assertEqual(self.payout_event(w, "transaction.success", "completed").status_code, 200)
        w.refresh_from_db()
        self.assertEqual(w.status, Withdrawal.Status.PAID)

    def test_a_failed_payout_returns_to_the_balance(self):
        w = self.grey_withdrawal()
        w.status = Withdrawal.Status.PROCESSING
        w.save()
        self.payout_event(w, "transaction.failed", "failed")
        w.refresh_from_db()
        self.assertEqual(w.status, Withdrawal.Status.FAILED)
        self.assertNotIn(w.status, Withdrawal.COMMITTED_STATUSES)

    def test_a_late_created_event_never_unpays(self):
        w = self.grey_withdrawal()
        w.status = Withdrawal.Status.PAID
        w.save()
        self.payout_event(w, "transaction.created", "processing")
        w.refresh_from_db()
        self.assertEqual(w.status, Withdrawal.Status.PAID)

    def test_a_duplicate_in_flight_asks_instead_of_failing(self):
        w = self.grey_withdrawal()
        conflict = FakeResponse(409, {"status": "failed", "error": "duplicate"})
        lookup = FakeResponse(200, {"status": "success", "data": [{
            "id": "uuid-1", "reference": "FEPY1IY568P", "client_reference": w.reference,
            "status": "completed"}]})
        with mock.patch.object(grey.requests, "request", side_effect=[conflict, lookup]):
            earnings_service.settle(w, Withdrawal.Status.PAID, self.lead)
        w.refresh_from_db()
        self.assertEqual(w.status, Withdrawal.Status.PAID)

    def test_a_rejected_payout_leaves_the_request_to_retry(self):
        w = self.grey_withdrawal()
        refused = FakeResponse(400, {"status": "failed", "error": "insufficient funds"})
        with mock.patch.object(grey.requests, "request", return_value=refused):
            with self.assertRaises(earnings_service.WithdrawalError) as caught:
                earnings_service.settle(w, Withdrawal.Status.PAID, self.lead)
        self.assertIn("insufficient funds", str(caught.exception))
        w.refresh_from_db()
        self.assertEqual(w.status, Withdrawal.Status.REQUESTED)

    def test_paystack_earners_still_go_through_paystack(self):
        nigerian = User.objects.create_user(
            "ngozi@ril.dev", "x", role=User.Role.EXPERT, bank_name="GTBank",
            bank_code="058", bank_account_number="0123456789",
            bank_account_name="Ngozi", paystack_recipient_code="RCP_1")
        with mock.patch.object(earnings_service, "summary",
                               return_value={"available_usd": Decimal("500")}):
            w = earnings_service.request_withdrawal(nigerian, Decimal("100"))
        self.assertEqual(w.provider, "paystack")
        with mock.patch("payments.transfers._post", return_value={
                "status": "pending", "transfer_code": "TRF", "reference": w.reference}) as post, \
                mock.patch.object(grey.requests, "request") as grey_call:
            earnings_service.settle(w, Withdrawal.Status.PAID, self.lead)
        post.assert_called_once()
        grey_call.assert_not_called()
