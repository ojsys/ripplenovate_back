"""Grey Business API: international collections and payouts.

Paystack still handles local (Nigerian) collections and payouts. Grey covers
what Paystack can't:

**Collections, by international bank transfer.** Grey has no checkout or card
API. Money comes in only as a deposit into the business's Grey account (USD,
GBP or EUR), which Grey reports with a `transaction.received` webhook. That
webhook carries the amount and the sender but none of our references. So an
invoice gets a short payment reference and the receiving account details, and
each deposit is recorded as a `GreyInflow` until it's matched to the invoice
it pays:

* automatically, when the deposit mentions the reference, or it's the only
  open transfer for exactly that amount and currency;
* otherwise by an administrator, from Django admin → Incoming Grey transfers.

A match runs the same `_mark_paid` path a verified Paystack charge does, so
the project, earnings and notifications don't depend on which rail paid.

**Payouts** to earners outside Nigeria, through `/v1/charge/payout`. The
withdrawal's own reference is sent as Grey's `reference`, which Grey treats as
an idempotency key: a retry returns the original payout instead of sending
the money twice. Settlement comes from the `transaction.success` and
`transaction.failed` webhooks, with `GET /api/v1/transactions?client_reference=`
as the fallback the scheduled `sync_payouts` job uses.

API keys are entered by an administrator (`GreySettings`) and stored
encrypted. `.env` is only a fallback.
"""
import hashlib
import hmac
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation

import requests
from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import grey_corridors
from .models import GreyInflow, GreySettings, Payment, Withdrawal

logger = logging.getLogger("ripple")

NAME = "grey"
BASE_URLS = {
    "sandbox": "https://businessapi-sandbox.grey.co",
    "production": "https://businessapi.grey.co",
}
TIMEOUT = 30
# What the earner sees on the payout.
TRANSFER_NARRATION = "RIPPLENOVATE LAB Withdrawal"
# Payment references look like RIL-7F3K2M9Q: short enough to type into a
# bank's "reference" box, distinctive enough to find in a narration.
REFERENCE_RE = re.compile(r"RIL-[0-9A-F]{8}")

# Grey payout statuses → ours. Anything not listed is still in flight.
_PAID = {"completed", "success", "successful"}
_FAILED = {"failed", "reversed", "cancelled", "canceled", "rejected", "declined"}


class GreyError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class Config:
    enabled: bool = False
    environment: str = "sandbox"
    public_key: str = ""
    secret_key: str = ""
    webhook_secret: str = ""
    collections_enabled: bool = False
    collection_fee_percent: Decimal = Decimal("0")
    auto_match_inflows: bool = True
    payouts_enabled: bool = False
    accounts: list = field(default_factory=list)

    @property
    def base_url(self):
        return BASE_URLS.get(self.environment, BASE_URLS["sandbox"])

    @property
    def ready(self):
        return self.enabled and bool(self.secret_key)

    @property
    def collections_ready(self):
        # Collections don't call Grey's API, but they need the webhook secret:
        # without it no deposit can ever be confirmed.
        return (self.enabled and self.collections_enabled
                and bool(self.accounts) and bool(self.webhook_secret))

    @property
    def payouts_ready(self):
        return self.ready and self.payouts_enabled


def config():
    """The live configuration. Read-only: never creates the settings row."""
    row = None
    try:
        row = (GreySettings.objects.prefetch_related("receiving_accounts")
               .filter(pk=1).first())
    except DatabaseError:  # table not migrated yet
        row = None
    env = Config(
        public_key=settings.GREY_PUBLIC_KEY,
        secret_key=settings.GREY_SECRET_KEY,
        webhook_secret=settings.GREY_WEBHOOK_SECRET,
        environment=(settings.GREY_ENVIRONMENT or "sandbox").lower(),
    )
    if row is None:
        # No admin row: keys from .env, but nothing switched on. Turning Grey
        # on is a decision someone makes in the admin.
        return env
    return Config(
        enabled=row.enabled,
        environment=row.environment,
        public_key=row.public_key or env.public_key,
        secret_key=row.secret_key or env.secret_key,
        webhook_secret=row.webhook_secret or env.webhook_secret,
        collections_enabled=row.collections_enabled,
        collection_fee_percent=row.collection_fee_percent or Decimal("0"),
        auto_match_inflows=row.auto_match_inflows,
        payouts_enabled=row.payouts_enabled,
        accounts=[a for a in row.receiving_accounts.all() if a.is_active],
    )


def collections_ready():
    return config().collections_ready


def payouts_ready():
    return config().payouts_ready


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _request(method, path, *, payload=None, params=None, idempotency_key=None, cfg=None):
    cfg = cfg or config()
    if not cfg.secret_key:
        raise GreyError("Grey isn't configured. An administrator needs to add the API "
                        "keys under Admin → Grey settings.")
    headers = {
        "Authorization": f"Bearer {cfg.secret_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if idempotency_key:
        headers["X-Idempotency-Key"] = idempotency_key
    try:
        resp = requests.request(method, f"{cfg.base_url}{path}", headers=headers,
                                json=payload, params=params, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise GreyError(f"Couldn't reach Grey: {exc}") from exc
    try:
        body = resp.json()
    except ValueError:
        body = {}
    failed = isinstance(body, dict) and str(body.get("status", "")).lower() == "failed"
    if not resp.ok or failed:
        message = ""
        if isinstance(body, dict):
            message = body.get("error") or body.get("message") or ""
        raise GreyError(message or f"Grey answered {resp.status_code}.",
                        status=resp.status_code)
    if isinstance(body, dict) and "data" in body:
        return body["data"]
    return body


def balances(cfg=None):
    data = _request("GET", "/v1/balances", cfg=cfg) or {}
    return data.get("balances", []) if isinstance(data, dict) else data


def check_connection(cfg=None):
    """For the admin's "Test connection": (ok, message)."""
    try:
        rows = balances(cfg=cfg)
    except GreyError as exc:
        return False, str(exc)
    if not rows:
        return True, "Connected. No wallets are provisioned yet."
    parts = [f"{r.get('currency')} {Decimal(str(r.get('available_balance') or 0)):,.2f}"
             for r in rows]
    return True, "Connected. Available: " + ", ".join(parts)


def rate(source_currency, destination_currency, amount, transaction_type="swap"):
    return _request("POST", "/v1/currency/rate", payload={
        "source_amount": float(amount),
        "source_currency": source_currency,
        "destination_currency": destination_currency,
        "transaction_type": transaction_type,
    })


def _money(value):
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _decimal(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Collections — international bank transfer
# ---------------------------------------------------------------------------

def collection_currencies(cfg=None):
    cfg = cfg or config()
    seen = []
    for account in cfg.accounts:
        if account.currency not in seen:
            seen.append(account.currency)
    return seen


def _account_for(cfg, currency):
    currency = (currency or "").upper()
    for account in cfg.accounts:
        if account.currency == currency:
            return account
    for account in cfg.accounts:
        if account.currency == "USD":
            return account
    return cfg.accounts[0] if cfg.accounts else None


def _amount_in(currency, total_usd):
    """What to ask the client to send in `currency` so we receive `total_usd`.

    Rounded *up* to the cent, so a conversion never leaves the invoice short.
    """
    if currency == "USD":
        return _money(total_usd), None
    quote = rate("USD", currency, total_usd)
    fx = _decimal((quote or {}).get("source_destination_currency_rate"))
    if not fx or fx <= 0:
        raise GreyError(f"Grey didn't return a USD→{currency} rate.")
    amount = (Decimal(total_usd) * fx).quantize(Decimal("0.01"), rounding=ROUND_UP)
    return amount, fx


def _instructions(payment):
    return (payment.raw or {}).get("instructions") or {}


def pending_transfer(project, change_order=None):
    """The open bank-transfer payment for this invoice, if one was started."""
    return (Payment.objects
            .filter(project=project, change_order=change_order, gateway=NAME,
                    status=Payment.Status.PENDING)
            .order_by("-created_at").first())


def instructions_payload(payment):
    info = _instructions(payment)
    return {
        "gateway": NAME,
        "reference": payment.reference,
        "status": payment.status,
        "currency": payment.currency,
        "amount": info.get("amount"),
        "amount_subunit": payment.amount_subunit,
        "usd_total": str(payment.usd_total),
        "fx_rate": info.get("fx_rate"),
        "account": info.get("account", {}),
        "created_at": payment.created_at,
    }


def initialize(project, user, change_order=None, share=None, currency=None):
    """Start (or resume) a bank-transfer payment for this invoice.

    A client who comes back to the page gets the *same* reference and
    instructions as before, provided they chose the same currency, rather than
    a new reference their transfer won't carry.
    """
    from .paystack import change_order_breakdown, quote_breakdown

    cfg = config()
    if not cfg.collections_ready:
        raise GreyError("International bank transfer isn't available right now.")
    account = _account_for(cfg, currency)
    if not account:
        raise GreyError("No receiving account is set up for bank transfers.")

    fee = cfg.collection_fee_percent
    breakdown = (change_order_breakdown(change_order, fee_percent=fee) if change_order
                 else quote_breakdown(project, fee_percent=fee))

    existing = pending_transfer(project, change_order)
    if (existing and existing.currency == account.currency
            and existing.usd_total == breakdown["total_usd"]):
        return instructions_payload(existing)

    amount, fx = _amount_in(account.currency, breakdown["total_usd"])

    with transaction.atomic():
        if existing:
            # Switched currency, or the quote was re-priced: the old
            # instructions are void. Marking them failed keeps a late transfer
            # against them out of auto-matching. An admin can still match one.
            existing.status = Payment.Status.FAILED
            existing.raw = {**(existing.raw or {}),
                            "superseded": True}
            existing.save(update_fields=["status", "raw"])
        payment = Payment.objects.create(
            project=project,
            change_order=change_order,
            invoice_share=share,
            gateway=NAME,
            reference=f"RIL-{uuid.uuid4().hex[:8].upper()}",
            amount_subunit=int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP)),
            currency=account.currency,
            usd_total=breakdown["total_usd"],
            status=Payment.Status.PENDING,
            raw={"instructions": {
                "amount": str(amount),
                "fx_rate": str(fx) if fx else None,
                "fee_percent": str(fee),
                "subtotal_usd": str(breakdown["subtotal_usd"]),
                "fee_usd": str(breakdown["fee_usd"]),
                "account": account.as_instructions(),
                "payer": share.payer_email if share else getattr(user, "email", ""),
            }},
        )
    return instructions_payload(payment)


def verify(reference):
    """Grey has nothing to ask about a pending transfer. The webhook decides."""
    payment = Payment.objects.select_related("project").filter(reference=reference).first()
    if not payment:
        raise GreyError("Unknown payment reference.")
    return payment


def _candidates(inflow):
    """Open bank-transfer payments that a deposit could still settle.

    Leaves out invoices that were paid some other way since: the project has
    left Quoted, or the change order is no longer awaiting payment.
    Matching one of those would collect the same invoice twice.
    """
    from django.db.models import Q
    from projects.models import ChangeOrder, Project

    still_open = (Q(change_order__isnull=True, project__stage=Project.Stage.QUOTED)
                  | Q(change_order__status=ChangeOrder.Status.AWAITING_PAYMENT))
    return (Payment.objects.select_related("project")
            .filter(still_open, gateway=NAME, status=Payment.Status.PENDING,
                    currency=inflow.currency.upper()))


def suggest(inflow):
    """The pending payment this deposit most likely settles, and how sure we are.

    Returns (payment, certain, why). A reference in the deposit is certain,
    as long as the amount covers the invoice. An amount that matches exactly
    one open transfer is certain too. Anything else is only a suggestion.
    """
    text = json.dumps(inflow.raw or {}).upper()
    cents = int((inflow.amount * 100).to_integral_value(rounding=ROUND_HALF_UP))
    pending = _candidates(inflow)

    for ref in set(REFERENCE_RE.findall(text)):
        payment = pending.filter(reference=ref).first()
        if payment:
            if cents >= payment.amount_subunit:
                return payment, True, f"Deposit quotes reference {ref}."
            return payment, False, (f"Deposit quotes reference {ref} but is short by "
                                    f"{(payment.amount_subunit - cents) / 100:,.2f} "
                                    f"{payment.currency}.")

    exact = list(pending.filter(amount_subunit=cents)[:2])
    if len(exact) == 1:
        return exact[0], True, "The only open transfer for exactly this amount."
    if len(exact) > 1:
        return exact[0], False, "More than one open transfer is for this amount."

    # Wire fees often shave a little off on the way. Offer the closest
    # invoice within 5%, but never apply it automatically.
    near = [p for p in pending
            if cents < p.amount_subunit and cents >= p.amount_subunit * 0.95]
    if near:
        near.sort(key=lambda p: p.amount_subunit - cents)
        best = near[0]
        return best, False, (f"Closest open transfer is {best.reference}, short by "
                             f"{(best.amount_subunit - cents) / 100:,.2f} {best.currency} "
                             "(probably bank charges).")
    return None, False, "No open transfer matches this deposit."


class MatchError(Exception):
    pass


def match(inflow, payment, actor=None, note=""):
    """Settle `payment` with `inflow`. Idempotent for the same pair."""
    from .paystack import _mark_paid

    with transaction.atomic():
        inflow = GreyInflow.objects.select_for_update().get(pk=inflow.pk)
        payment = Payment.objects.select_for_update().select_related("project").get(
            pk=payment.pk)
        if inflow.payment_id == payment.id:
            return payment
        if inflow.status == GreyInflow.Status.MATCHED:
            raise MatchError("This deposit is already matched to another invoice.")
        if payment.status == Payment.Status.SUCCESS:
            raise MatchError(f"{payment.reference} is already paid.")
        if GreyInflow.objects.filter(payment=payment).exists():
            raise MatchError(f"{payment.reference} already has a deposit matched to it.")
        inflow.status = GreyInflow.Status.MATCHED
        inflow.payment = payment
        inflow.matched_by = actor
        inflow.matched_at = timezone.now()
        inflow.match_note = (note or inflow.match_note)[:255]
        inflow.save(update_fields=["status", "payment", "matched_by", "matched_at",
                                   "match_note"])
        raw = {**(payment.raw or {}), "inflow": inflow.raw,
               "matched_by": getattr(actor, "email", None) or "auto"}
        _mark_paid(payment, raw)
    logger.info("grey deposit %s matched to %s", inflow.transaction_id, payment.reference)
    return payment


def record_inflow(event):
    """Store a `transaction.received` event. Matches it when that's certain."""
    tx_id = str(event.get("transaction_id") or event.get("transaction_reference") or "")
    if not tx_id:
        logger.warning("grey inflow with no transaction id: %s", event)
        return None
    amount = _decimal(event.get("amount")) or Decimal("0")
    currency = (event.get("destination_currency") or event.get("source_currency")
                or "USD").upper()
    sender = event.get("sender") or {}
    inflow, created = GreyInflow.objects.get_or_create(
        transaction_id=tx_id,
        defaults={
            "transaction_reference": str(event.get("transaction_reference") or "")[:120],
            "amount": _money(amount),
            "currency": currency[:8],
            "sender": sender,
            "sender_name": str(sender.get("name") or "")[:200],
            "raw": event,
            "received_at": parse_datetime(str(event.get("completed_at") or "")) or timezone.now(),
        },
    )
    if not created:
        return inflow  # a redelivery

    payment, certain, why = suggest(inflow)
    inflow.suggested_payment = payment
    inflow.match_note = why[:255]
    inflow.save(update_fields=["suggested_payment", "match_note"])
    if payment and certain and config().auto_match_inflows:
        try:
            match(inflow, payment, note=f"Matched automatically. {why}")
        except MatchError as exc:
            logger.warning("grey auto-match for %s skipped: %s", tx_id, exc)
    if inflow.status == GreyInflow.Status.UNMATCHED:
        from . import notifications
        notifications.notify_grey_inflow_needs_match(inflow)
    return inflow


# ---------------------------------------------------------------------------
# Payouts
# ---------------------------------------------------------------------------

def _apply_payout_state(withdrawal, data, actor=None):
    """Map a Grey transaction (payout response, fetch, or webhook) onto ours."""
    state = str(data.get("status") or "").lower()
    event = str(data.get("event_type") or "")
    if event == "transaction.success":
        state = "completed"
    elif event == "transaction.failed":
        state = "failed"

    withdrawal.provider = NAME
    withdrawal.transfer_reference = str(
        data.get("reference") or data.get("transaction_reference")
        or withdrawal.transfer_reference)[:100]
    withdrawal.transfer_code = str(
        data.get("id") or data.get("transaction_id") or withdrawal.transfer_code)[:100]
    withdrawal.transfer_raw = data
    dest = _decimal(data.get("destination_amount"))
    if dest is not None:
        withdrawal.destination_amount = _money(dest)
    fee = _decimal(data.get("fee", data.get("fees")))
    if fee is not None:
        withdrawal.provider_fee = _money(fee)

    if state in _PAID:
        if withdrawal.status != Withdrawal.Status.PAID or not withdrawal.processed_at:
            withdrawal.processed_at = timezone.now()
        withdrawal.status = Withdrawal.Status.PAID
        withdrawal.failure_reason = ""
    elif state in _FAILED:
        withdrawal.status = Withdrawal.Status.FAILED
        withdrawal.failure_reason = str(
            data.get("failure_reason") or data.get("message") or data.get("reason")
            or f"Grey reported the payout {state}.")[:255]
    else:
        withdrawal.status = Withdrawal.Status.PROCESSING

    if actor is not None:
        withdrawal.processed_by = actor
    withdrawal.save()
    return withdrawal


def payout_body(withdrawal):
    corridor = grey_corridors.get(withdrawal.payout_corridor)
    if not corridor:
        raise GreyError("This payout has no Grey payout method on it. The earner "
                        "needs to set up their payout account again.")
    beneficiary = dict(withdrawal.beneficiary or {})
    beneficiary["destination"] = corridor["destination"]
    return {
        "source_amount": float(withdrawal.amount_usd),
        "source_currency": "USD",
        "destination_currency": corridor["currency"],
        "description": TRANSFER_NARRATION,
        "reference": withdrawal.reference,
        "beneficiary": beneficiary,
    }


def send_payout(withdrawal, actor=None):
    """Send the payout. Safe to call twice: Grey replays on the same reference."""
    if withdrawal.status in Withdrawal.FINAL_STATUSES:
        raise GreyError(
            f"This payout is already {withdrawal.get_status_display().lower()}.")
    cfg = config()
    if not cfg.payouts_ready:
        raise GreyError("Grey payouts are switched off. Turn them on under "
                        "Admin → Grey settings, or record this payout manually.")
    try:
        data = _request("POST", "/v1/charge/payout", payload=payout_body(withdrawal),
                        idempotency_key=withdrawal.reference, cfg=cfg)
    except GreyError as exc:
        if exc.status == 409:
            # The same payout is already being processed: ask where it stands
            # rather than treating it as a failure.
            return verify_payout(withdrawal)
        raise
    return _apply_payout_state(withdrawal, data or {}, actor=actor)


def verify_payout(withdrawal):
    rows = _request("GET", "/api/v1/transactions",
                    params={"client_reference": withdrawal.reference})
    if isinstance(rows, dict):
        rows = rows.get("transactions") or rows.get("data") or []
    # Only a row carrying our own reference counts. If Grey ever ignored the
    # filter, "the first transaction" would be someone else's payout.
    rows = [r for r in (rows or [])
            if str(r.get("client_reference") or "") == withdrawal.reference]
    if not rows:
        raise GreyError("Grey has no payout with this reference yet.")
    return _apply_payout_state(withdrawal, rows[0])


def handle_payout_event(event):
    """Apply a transaction.created/success/failed webhook to its withdrawal."""
    reference = str(event.get("client_reference") or "")
    withdrawal = None
    if reference:
        withdrawal = Withdrawal.objects.select_related("user").filter(
            reference=reference).first()
    if not withdrawal and event.get("transaction_reference"):
        withdrawal = Withdrawal.objects.select_related("user").filter(
            transfer_reference=event["transaction_reference"]).first()
    if not withdrawal:
        logger.info("grey %s for a transaction we didn't send (%s)",
                    event.get("event_type"), reference or event.get("transaction_reference"))
        return None
    if withdrawal.status == Withdrawal.Status.PAID and \
            event.get("event_type") == "transaction.created":
        return withdrawal  # a late "created" mustn't move a paid payout back
    return _apply_payout_state(withdrawal, event)


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------

def verify_signature(raw_body, header, secret=None):
    secret = secret if secret is not None else config().webhook_secret
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256="):].strip())
