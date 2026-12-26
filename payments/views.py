import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from rest_framework import status
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from accounts import impersonation
from accounts.models import SiteSettings
from projects.access import can_access_project, can_pay
from projects.models import Project

from . import earnings as earnings_service
from . import gateways, grey, grey_corridors, invoice_pdf, notifications, paystack
from . import stripe_gateway, transfers
from . import invoice_shares as share_service
from . import refunds as refund_service
from .models import Earning, InvoiceShare, Payment, Refund, Withdrawal
from .serializers import (
    EarningSerializer,
    PayoutAccountSerializer,
    RefundCreateSerializer,
    RefundSerializer,
    ResolveAccountSerializer,
    TransferOtpSerializer,
    WithdrawalCreateSerializer,
    WithdrawalSerializer,
    WithdrawalSettleSerializer,
)

logger = logging.getLogger("ripple")

# What starting or confirming a charge can fail with, whichever rail it's on.
GATEWAY_ERRORS = (paystack.PaystackError, stripe_gateway.StripeError, grey.GreyError)


def _method_args(request):
    """Which way the payer chose to pay. Absent means the card rail, as before."""
    data = request.data if hasattr(request, "data") else {}
    method = (data.get("method") or "").strip().lower() or None
    currency = (data.get("currency") or "").strip().upper() or None
    return {"method": method, "currency": currency}


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def initialize_payment(request, pk):
    project = Project.objects.filter(pk=pk).first()
    if not project:
        return Response({"detail": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
    if not can_pay(request.user, project):
        raise PermissionDenied("Only the project's client can pay this invoice.")
    if project.stage != Project.Stage.QUOTED:
        return Response(
            {"detail": "This invoice isn't ready for payment."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        result = gateways.initialize(project, request.user, **_method_args(request))
    except gateways.UnsupportedCurrency as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except GATEWAY_ERRORS as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
    return Response(result)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def initialize_change_order_payment(request, pk):
    """The client paying for extra scope on a project already underway.

    A separate charge from the original invoice, deliberately: `quote_usd`
    locks at payment so the settled invoice and the snapshotted earnings can
    never disagree, and a change order adds contract value beside it rather
    than editing it.
    """
    from projects.models import ChangeOrder

    order = (ChangeOrder.objects.select_related("project")
             .filter(pk=pk).first())
    if not order:
        return Response({"detail": "Change order not found."},
                        status=status.HTTP_404_NOT_FOUND)
    if not can_pay(request.user, order.project):
        raise PermissionDenied("Only the project's client can pay for this.")
    if not order.is_payable:
        return Response(
            {"detail": f"This change order is already {order.get_status_display().lower()}."},
            status=status.HTTP_400_BAD_REQUEST)
    try:
        result = gateways.initialize(order.project, request.user, change_order=order,
                                     **_method_args(request))
    except gateways.UnsupportedCurrency as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except GATEWAY_ERRORS as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
    return Response(result)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def verify_payment(request, reference):
    try:
        payment = gateways.verify(reference)
    except GATEWAY_ERRORS as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
    return Response({
        "reference": payment.reference,
        "status": payment.status,
        "project_id": payment.project_id,
        "project_stage": payment.project.stage,
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def invoice(request, pk):
    """Invoice breakdown for the client's payment screen."""
    project = Project.objects.filter(pk=pk).first()
    if not project:
        return Response({"detail": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
    # Scoped to the project. The old check passed any delivery lead, which is
    # every lead on the platform — and the quote, the fee and the client are
    # nobody else's business.
    if not can_access_project(request.user, project):
        raise PermissionDenied("Not your invoice.")
    breakdown = paystack.quote_breakdown(project)
    currency, amount_subunit = paystack.charge_amount(breakdown["total_usd"])
    latest = project.payments.filter(status=Payment.Status.SUCCESS).first()
    return Response({
        "project_id": project.id,
        "code": project.code,
        "title": project.title,
        "category": project.category,
        "subtotal_usd": str(breakdown["subtotal_usd"]),
        "fee_usd": str(breakdown["fee_usd"]),
        "total_usd": str(breakdown["total_usd"]),
        "fee_percent": settings.PAYSTACK_FEE_PERCENT,
        "charge_currency": currency,
        "charge_amount_subunit": amount_subunit,
        "usd_to_ngn_rate": str(paystack.usd_to_ngn_rate()) if currency == "NGN" else None,
        "is_paid": project.is_paid,
        "public_key": settings.PAYSTACK_PUBLIC_KEY,
        "paid_reference": latest.reference if latest else None,
        "payment_methods": gateways.payment_methods(project),
    })


def _require_earner_role(user):
    """Someone whose role earns — regardless of whether they're approved yet.

    Setting up *where* you would be paid is part of onboarding, and a partner
    fills it in while their application is still under review. Gating this on
    approval left the payout step of the wizard showing a spinner forever, so
    people skipped past it and arrived with no bank account on file.
    """
    if user.role not in (user.Role.EXPERT, user.Role.DELIVERY_LEAD,
                         user.Role.BUSINESS_DEV):
        raise PermissionDenied(
            "Payout accounts are for experts, delivery leads and business developers."
        )


def _require_earner(user):
    """Someone who may actually see or draw money. Approval matters here."""
    _require_earner_role(user)
    if user.needs_approval and not user.is_approved:
        raise PermissionDenied(
            "Your account is still being reviewed — earnings unlock once it's approved."
        )
    if not user.can_earn:
        raise PermissionDenied(
            "Earnings are for experts, delivery leads and business developers."
        )


def _require_settler(user):
    """Only an approved delivery lead / admin settles payouts — never their own."""
    if user.role != user.Role.DELIVERY_LEAD and not user.is_superuser:
        raise PermissionDenied("Only a delivery lead can settle payout requests.")
    if not user.is_approved:
        raise PermissionDenied("Your delivery lead account is still being reviewed.")


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def earnings(request):
    """The signed-in earner's balance, ledger, and payout history."""
    user = request.user
    _require_earner(user)
    # Settle anything Paystack has finished with before reading balances, so
    # the page never shows "Sending" for money that has already landed.
    sending = Withdrawal.objects.filter(status=Withdrawal.Status.PROCESSING)
    if not (user.role == user.Role.DELIVERY_LEAD or user.is_superuser):
        sending = sending.filter(user=user)
    if transfers.any_enabled():
        transfers.reconcile(sending.select_related("user"))
    summary = earnings_service.summary(user)
    currency = settings.PAYSTACK_CURRENCY
    payload = {
        # Decimals as strings so no cent is lost to a float on the way out.
        **{key: str(value) for key, value in summary.items()},
        "payout_currency": currency,
        "usd_to_ngn_rate": str(paystack.usd_to_ngn_rate()) if currency == "NGN" else None,
        # The headline quotes the site default; this says whether it's the whole story.
        "has_custom_splits": earnings_service.has_custom_splits(user),
        "payout_account": _account_payload(user),
        "transfers_enabled": transfers.transfers_enabled(),
        "grey_payouts_enabled": grey.payouts_ready(),
        "earnings": EarningSerializer(
            Earning.objects.filter(user=user).select_related("project"), many=True
        ).data,
        "withdrawals": WithdrawalSerializer(
            Withdrawal.objects.filter(user=user), many=True
        ).data,
    }
    if user.role == user.Role.DELIVERY_LEAD or user.is_superuser:
        # A lead also settles everyone else's requests (but never their own).
        queue = Withdrawal.objects.filter(
            status__in=Withdrawal.OPEN_STATUSES
        ).exclude(user=user).select_related("user")
        payload["payout_queue"] = WithdrawalSerializer(queue, many=True).data
    return Response(payload)


def _grey_payouts_offered():
    """Earners may pick Grey once an administrator has turned its payouts on."""
    cfg = grey.config()
    return cfg.enabled and cfg.payouts_enabled


def _account_payload(user):
    corridor = grey_corridors.get(user.grey_corridor)
    return {
        "rail": user.payout_rail,
        "bank_name": user.bank_name,
        "bank_code": user.bank_code,
        "bank_account_number": user.bank_account_number,
        "bank_account_name": user.bank_account_name,
        "grey_corridor": user.grey_corridor,
        "grey_corridor_title": corridor["title"] if corridor else "",
        "grey_beneficiary": user.grey_beneficiary or {},
        "grey_available": _grey_payouts_offered(),
        "is_complete": user.has_payout_account,
    }


@api_view(["GET", "PUT"])
@permission_classes([IsAuthenticated])
def payout_account(request):
    """The signed-in earner's own bank account — read and update, nobody else's."""
    _require_earner_role(request.user)
    if request.method == "PUT":
        # Repointing where somebody's money lands, from inside their account,
        # is indistinguishable from them doing it. Reading it is fine — that's
        # most of what support needs.
        impersonation.forbid_while_impersonating(
            request, "Changing a payout account")
        rail = (request.data.get("rail") or "paystack").strip().lower()
        if rail == "grey":
            return _save_grey_account(request)
        serializer = PayoutAccountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = request.user
        changed = (
            user.bank_code != data["bank_code"]
            or user.bank_account_number != data["bank_account_number"]
        )
        user.bank_name = data["bank_name"].strip()
        user.bank_code = data["bank_code"].strip()
        user.bank_account_number = data["bank_account_number"]
        user.bank_account_name = data["bank_account_name"].strip()
        user.payout_rail = "paystack"
        if changed:
            # A new account needs a new Paystack recipient — never pay the old one.
            user.paystack_recipient_code = ""
        user.save(update_fields=[
            "bank_name", "bank_code", "bank_account_number", "bank_account_name",
            "paystack_recipient_code", "payout_rail",
        ])
    return Response(_account_payload(request.user))


def _save_grey_account(request):
    """An earner's international payout account, in their Grey corridor's shape.

    Grey has no way to look up an account holder's name the way Paystack does,
    so the fields are checked against the corridor's own rules and saved as
    given. Grey rejects the payout itself if the bank does.
    """
    if not _grey_payouts_offered():
        return Response({"detail": "International payouts aren't available yet."},
                        status=status.HTTP_400_BAD_REQUEST)
    key = (request.data.get("grey_corridor") or "").strip()
    try:
        beneficiary = grey_corridors.validate(key, request.data.get("grey_beneficiary"))
    except grey_corridors.BeneficiaryError as exc:
        return Response({"detail": "Check the highlighted fields.", "errors": exc.errors},
                        status=status.HTTP_400_BAD_REQUEST)
    user = request.user
    user.payout_rail = "grey"
    user.grey_corridor = key
    user.grey_beneficiary = beneficiary
    user.save(update_fields=["payout_rail", "grey_corridor", "grey_beneficiary"])
    return Response(_account_payload(user))


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def grey_payout_corridors(request):
    """The countries and methods Grey can pay into, with each one's form fields."""
    _require_earner_role(request.user)
    if not _grey_payouts_offered():
        return Response({"available": False, "corridors": []})
    return Response({"available": True, "corridors": grey_corridors.all_corridors()})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def payout_banks(request):
    """Banks Paystack can pay into, for the account picker."""
    _require_earner_role(request.user)
    try:
        return Response({"banks": transfers.list_banks()})
    except paystack.PaystackError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def resolve_account(request):
    """Confirm an account number really belongs to the name on it."""
    _require_earner_role(request.user)
    serializer = ResolveAccountSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        result = transfers.resolve_account(
            serializer.validated_data["account_number"],
            serializer.validated_data["bank_code"],
        )
    except paystack.PaystackError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response(result)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_withdrawal(request):
    """An expert or delivery lead withdraws part of their available balance."""
    _require_earner(request.user)
    impersonation.forbid_while_impersonating(request, "Requesting a withdrawal")
    serializer = WithdrawalCreateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        withdrawal = earnings_service.request_withdrawal(
            request.user, serializer.validated_data["amount_usd"]
        )
    except earnings_service.WithdrawalError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    notifications.notify_withdrawal_requested(withdrawal)
    return Response(
        WithdrawalSerializer(withdrawal).data, status=status.HTTP_201_CREATED
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def settle_withdrawal(request, pk):
    """Mark someone else's payout request processing / paid / rejected."""
    _require_settler(request.user)
    withdrawal = Withdrawal.objects.select_related("user").filter(pk=pk).first()
    if not withdrawal:
        return Response({"detail": "Withdrawal not found."}, status=status.HTTP_404_NOT_FOUND)
    serializer = WithdrawalSettleSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        earnings_service.settle(
            withdrawal,
            serializer.validated_data["status"],
            request.user,
            serializer.validated_data.get("note", ""),
            manual=serializer.validated_data.get("manual", False),
        )
    except earnings_service.WithdrawalError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    # "Sending" isn't news for the earner — they hear when it lands or fails.
    if withdrawal.status != Withdrawal.Status.PROCESSING:
        notifications.notify_withdrawal_settled(withdrawal)
    return Response(WithdrawalSerializer(withdrawal).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def sync_withdrawal(request, pk):
    """Re-check a payout with Paystack — for when a webhook hasn't landed."""
    _require_settler(request.user)
    withdrawal = Withdrawal.objects.select_related("user").filter(pk=pk).first()
    if not withdrawal:
        return Response({"detail": "Withdrawal not found."}, status=status.HTTP_404_NOT_FOUND)
    before = withdrawal.status
    try:
        transfers.verify(withdrawal)
    except transfers.payout_errors() as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    if withdrawal.status != before and withdrawal.status != Withdrawal.Status.PROCESSING:
        notifications.notify_withdrawal_settled(withdrawal)
    return Response(WithdrawalSerializer(withdrawal).data)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def finalize_withdrawal(request, pk):
    """Supply the OTP when Paystack holds a transfer for confirmation."""
    _require_settler(request.user)
    withdrawal = Withdrawal.objects.select_related("user").filter(pk=pk).first()
    if not withdrawal:
        return Response({"detail": "Withdrawal not found."}, status=status.HTTP_404_NOT_FOUND)
    serializer = TransferOtpSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        transfers.finalize(withdrawal, serializer.validated_data["otp"])
    except transfers.payout_errors() as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    if withdrawal.status != Withdrawal.Status.PROCESSING:
        notifications.notify_withdrawal_settled(withdrawal)
    return Response(WithdrawalSerializer(withdrawal).data)


@csrf_exempt
def paystack_webhook(request):
    """Paystack server-to-server events. Verifies the signature, then marks paid."""
    if request.method != "POST":
        return HttpResponse(status=405)

    signature = request.headers.get("x-paystack-signature", "")
    secret = settings.PAYSTACK_SECRET_KEY.encode()
    expected = hmac.new(secret, request.body, hashlib.sha512).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return HttpResponse(status=401)

    try:
        event = json.loads(request.body.decode())
    except (ValueError, UnicodeDecodeError):
        return HttpResponse(status=400)

    name = event.get("event")
    data = event.get("data", {})

    if name == "charge.success":
        payment = Payment.objects.select_related("project", "project__client").filter(
            reference=data.get("reference")
        ).first()
        if payment:
            paystack._mark_paid(payment, data)

    # Payouts: Paystack's word is final on whether the money actually moved.
    elif name in ("transfer.success", "transfer.failed", "transfer.reversed"):
        withdrawal = transfers.handle_webhook_event(name, data)
        if withdrawal and withdrawal.status != Withdrawal.Status.PROCESSING:
            notifications.notify_withdrawal_settled(withdrawal)

    # Always 200 so Paystack stops retrying a handled event.
    return HttpResponse(status=200)


# ---------------------------------------------------------------------------
# Refunds
# ---------------------------------------------------------------------------

def _may_refund(user, project):
    """Who can put a refund on a project: its lead, or an admin."""
    if user.is_superuser:
        return True
    return (user.role == user.Role.DELIVERY_LEAD
            and project.lead_id == user.id
            and user.is_approved)


def _refund_payload(refund):
    return RefundSerializer(refund).data


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def project_refunds(request, pk):
    """List a project's refunds, or raise a new one.

    GET is open to anyone on the project — a client is entitled to see what
    they've been refunded without asking. POST is the delivery side only.
    """
    project = Project.objects.filter(pk=pk).first()
    if not project:
        return Response({"detail": "Project not found."},
                        status=status.HTTP_404_NOT_FOUND)
    if not can_access_project(request.user, project):
        raise PermissionDenied("Not your project.")

    if request.method == "GET":
        rows = project.refunds.select_related("requested_by", "approved_by")
        return Response({
            "refunds": RefundSerializer(rows, many=True).data,
            # What another refund would cost, so a lead sees the funding split
            # before committing rather than after.
            "collected_usd": str(project.collected_usd),
            "refunded_usd": str(project.refunded_usd),
            "refundable_usd": str(project.refundable_usd),
            "free_refund_usd": str(project.free_refund_usd),
            "admin_threshold_usd": str(
                SiteSettings.load().refund_admin_threshold_usd),
        })

    if not _may_refund(request.user, project):
        raise PermissionDenied(
            "Only this project's delivery lead or an administrator can refund it."
        )
    serializer = RefundCreateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    try:
        refund = refund_service.request_refund(
            project, request.user,
            serializer.validated_data["amount_usd"],
            serializer.validated_data["reason"],
        )
    except refund_service.RefundError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    # An approved refund still has to actually move; a requested one waits.
    if refund.status == Refund.Status.APPROVED:
        _send_refund(refund, request.user)
    notifications.notify_refund_raised(refund)
    return Response(_refund_payload(refund), status=status.HTTP_201_CREATED)


def _send_refund(refund, actor, manually=False):
    """Move an approved refund, or record it if transfers are off.

    Mirrors how payouts already work: when the gateway is disabled the platform
    is returning money by hand, and the ledger has to agree with reality either
    way.
    """
    payment = (refund.project.payments
               .filter(status=Payment.Status.SUCCESS)
               .order_by("-paid_at", "-id").first())
    if manually or not payment:
        # Nothing to reverse at a gateway — record it and let a human chase.
        return refund_service.settle(refund, manually=True)
    # Down the rail it came up. Re-routing a refund to today's default would
    # try to return money through a provider that never received it.
    if not gateways.refunds_enabled(payment):
        return refund_service.settle(refund, manually=True)
    try:
        raw = gateways.refund(payment, refund.amount_usd)
    except GATEWAY_ERRORS as exc:
        return refund_service.mark_failed(refund, str(exc))
    return refund_service.settle(
        refund, gateway=payment.gateway,
        gateway_reference=str(raw.get("id") or ""), gateway_raw=raw,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def decide_refund(request, pk):
    """An administrator approving or rejecting a refund above the lead's limit."""
    refund = Refund.objects.select_related("project").filter(pk=pk).first()
    if not refund:
        return Response({"detail": "Refund not found."},
                        status=status.HTTP_404_NOT_FOUND)
    decision = (request.data.get("decision") or "").strip()
    if decision not in ("approve", "reject"):
        return Response({"detail": "Decide either approve or reject."},
                        status=status.HTTP_400_BAD_REQUEST)
    try:
        if decision == "approve":
            refund_service.approve_refund(refund, request.user)
            _send_refund(refund, request.user)
        else:
            refund_service.reject_refund(
                refund, request.user, request.data.get("reason", ""))
    except refund_service.RefundError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    notifications.notify_refund_decided(refund)
    return Response(_refund_payload(refund))


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def refund_queue(request):
    """Refunds waiting on an administrator, plus the reserve's own position."""
    if not request.user.is_superuser:
        raise PermissionDenied("Only an administrator can see the refund queue.")
    pending = (Refund.objects
               .filter(status=Refund.Status.REQUESTED)
               .select_related("project", "requested_by"))
    return Response({
        "pending": RefundSerializer(pending, many=True).data,
        "reserve_balance_usd": str(refund_service.reserve_balance()),
        "reserve_percent": str(SiteSettings.load().reserve_percent),
    })


@csrf_exempt
def grey_webhook(request):
    """Grey server-to-server events: deposits in, and payouts out.

    Public URL, so the signature is the whole security model: HMAC-SHA256 of
    the raw body with the webhook secret saved in Grey settings. Checked
    before anything is parsed.
    """
    if request.method != "POST":
        return HttpResponse(status=405)
    if not grey.verify_signature(request.body,
                                 request.headers.get("X-Webhook-Signature", "")):
        logger.warning("Rejected a Grey webhook: bad or missing signature.")
        return HttpResponse(status=401)
    try:
        event = json.loads(request.body.decode())
    except (ValueError, UnicodeDecodeError):
        return HttpResponse(status=400)

    from django.core.cache import cache
    delivery = request.headers.get("X-Webhook-Delivery-ID", "")
    if delivery and not cache.add(f"ril:grey:delivery:{delivery}", 1, 60 * 60 * 24):
        return HttpResponse(status=200)  # already handled this delivery

    name = event.get("event_type") or request.headers.get("X-Webhook-Event", "")
    try:
        if name == "transaction.received":
            grey.record_inflow(event)
        elif name in ("transaction.created", "transaction.success", "transaction.failed"):
            withdrawal = grey.handle_payout_event(event)
            if withdrawal and withdrawal.status in (Withdrawal.Status.PAID,
                                                    Withdrawal.Status.FAILED):
                notifications.notify_withdrawal_settled(withdrawal)
    except Exception as exc:  # noqa: BLE001
        # Unlike Stripe, ask Grey to retry: a deposit that fails to record
        # here has no other way back in. Forget the delivery id so the retry
        # isn't skipped as a duplicate.
        if delivery:
            cache.delete(f"ril:grey:delivery:{delivery}")
        logger.error("Grey event %s failed: %s", name, exc)
        return HttpResponse(status=500)
    return HttpResponse(status=200)


@csrf_exempt
def stripe_webhook(request):
    """Stripe server-to-server events.

    The signature check is the whole security model here: this URL is public,
    and without it anybody could mark their own project paid. It is done before
    the body is parsed, on the raw bytes, because that is what was signed.
    """
    if request.method != "POST":
        return HttpResponse(status=405)
    try:
        event = stripe_gateway.verify_webhook(
            request.body, request.headers.get("stripe-signature", ""))
    except stripe_gateway.StripeError as exc:
        logger.warning("Rejected a Stripe webhook: %s", exc)
        return HttpResponse(status=401)

    try:
        stripe_gateway.handle_event(event)
    except Exception as exc:  # noqa: BLE001
        # A 500 makes Stripe retry, which is right for a transient fault and
        # wrong for a poisoned event that will fail forever. Logged and
        # acknowledged; the verify-on-return path is the backstop.
        logger.error("Stripe event %s failed: %s", event.get("id"), exc)
    return HttpResponse(status=200)


# ---------------------------------------------------------------------------
# Shared invoices — sending a quote to the organisation that pays it
# ---------------------------------------------------------------------------

def _share_payload(item):
    return {
        "id": item.id,
        "payer_email": item.payer_email,
        "payer_name": item.payer_name,
        "note": item.note,
        "sent_by": (item.sent_by.full_name or item.sent_by.email) if item.sent_by else None,
        "created_at": item.created_at,
        "last_sent_at": item.last_sent_at,
        "is_active": item.is_active,
        "paid": item.payments.filter(status=Payment.Status.SUCCESS).exists(),
    }


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def invoice_shares(request, pk):
    """List who a project's invoice was sent to, or send it to someone new."""
    from .serializers import InvoiceShareCreateSerializer

    project = Project.objects.filter(pk=pk).first()
    if not project:
        return Response({"detail": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
    if not can_access_project(request.user, project):
        raise PermissionDenied("Not your project.")
    allowed = share_service.can_share(request.user, project)

    if request.method == "GET":
        rows = project.invoice_shares.select_related("sent_by") if allowed else []
        return Response({
            "can_share": allowed and share_service.is_shareable(project),
            "shares": [_share_payload(s) for s in rows],
        })

    if not allowed:
        raise PermissionDenied(
            "Only the client, the delivery lead or the business developer on this "
            "project can send its invoice for payment.")
    serializer = InvoiceShareCreateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    try:
        item = share_service.share(
            project, request.user, data["email"],
            name=data.get("name", ""), note=data.get("note", ""))
    except share_service.ShareError as exc:
        code = (status.HTTP_502_BAD_GATEWAY if exc.__cause__
                else status.HTTP_400_BAD_REQUEST)
        return Response({"detail": str(exc)}, status=code)
    return Response(_share_payload(item), status=status.HTTP_201_CREATED)


def _own_share(request, pk):
    item = (InvoiceShare.objects.select_related("project", "sent_by")
            .filter(pk=pk).first())
    if not item:
        return None
    if not share_service.can_share(request.user, item.project):
        raise PermissionDenied("Not your invoice to manage.")
    return item


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def resend_invoice_share(request, pk):
    item = _own_share(request, pk)
    if not item:
        return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
    try:
        share_service.resend(item, request.user)
    except share_service.ShareError as exc:
        code = (status.HTTP_502_BAD_GATEWAY if exc.__cause__
                else status.HTTP_400_BAD_REQUEST)
        return Response({"detail": str(exc)}, status=code)
    return Response(_share_payload(item))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def revoke_invoice_share(request, pk):
    item = _own_share(request, pk)
    if not item:
        return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
    share_service.revoke(item, request.user)
    return Response(_share_payload(item))


def _pdf_response(project, share=None):
    body = invoice_pdf.render(project, share)
    response = HttpResponse(body, content_type="application/pdf")
    response["Content-Disposition"] = (
        f'attachment; filename="{invoice_pdf.filename(project)}"')
    return response


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def invoice_pdf_download(request, pk):
    """The invoice PDF for anyone on the project — to forward it by hand."""
    project = Project.objects.filter(pk=pk).first()
    if not project:
        return Response({"detail": "Project not found."}, status=status.HTTP_404_NOT_FOUND)
    if not can_access_project(request.user, project):
        raise PermissionDenied("Not your invoice.")
    return _pdf_response(project)


# --- Public: the payer's side. No sign-in, by design. -----------------------
#
# The emailed token is the payer's only credential and the only thing checked.
# Authentication is switched off entirely (not just permissions) so a stale
# JWT left in the payer's browser from some unrelated visit can't turn into a
# 401 on a page that needs no login. Nothing here can change an amount: every
# figure is derived from the quote on the server.

def _public_share_or_404(token):
    item = share_service.for_token(token)
    if not item:
        return None, Response(
            {"detail": "This payment link isn't valid any more. "
                       "Ask whoever sent it for a new one."},
            status=status.HTTP_404_NOT_FOUND)
    return item, None


@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def public_invoice(request, token):
    item, error = _public_share_or_404(token)
    if error:
        return error
    project = item.project
    breakdown = paystack.quote_breakdown(project)
    currency, amount_subunit = paystack.charge_amount(breakdown["total_usd"])
    paid = project.payments.filter(status=Payment.Status.SUCCESS,
                                   change_order__isnull=True).first()
    org = getattr(project, "organisation", None)
    return Response({
        "code": project.code,
        "title": project.title,
        "category": project.category,
        "on_behalf_of": (getattr(org, "name", "") or project.company
                         or project.client.full_name or ""),
        "payer_email": item.payer_email,
        "payer_name": item.payer_name,
        "note": item.note,
        "issued_at": item.created_at,
        "subtotal_usd": str(breakdown["subtotal_usd"]),
        "fee_usd": str(breakdown["fee_usd"]),
        "total_usd": str(breakdown["total_usd"]),
        "fee_percent": settings.PAYSTACK_FEE_PERCENT,
        "charge_currency": currency,
        "charge_amount_subunit": amount_subunit,
        "usd_to_ngn_rate": str(paystack.usd_to_ngn_rate()) if currency == "NGN" else None,
        "is_paid": project.is_paid,
        "is_payable": project.stage == Project.Stage.QUOTED,
        "is_cancelled": project.stage == Project.Stage.CANCELLED,
        "paid_reference": paid.reference if paid else None,
        "payment_methods": gateways.payment_methods(project),
    })


@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def public_invoice_pdf(request, token):
    item, error = _public_share_or_404(token)
    if error:
        return error
    return _pdf_response(item.project, item)


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def public_initialize_payment(request, token):
    item, error = _public_share_or_404(token)
    if error:
        return error
    project = item.project
    if project.stage != Project.Stage.QUOTED:
        return Response(
            {"detail": "This invoice has already been paid." if project.is_paid
             else "This invoice isn't open for payment."},
            status=status.HTTP_400_BAD_REQUEST)
    try:
        result = gateways.initialize(project, None, share=item, **_method_args(request))
    except gateways.UnsupportedCurrency as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except GATEWAY_ERRORS as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
    return Response(result)


@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def public_verify_payment(request, token, reference):
    """Confirm a payer's charge. Scoped to the link's own payments, so a token
    can't be used to probe references from elsewhere on the platform."""
    item, error = _public_share_or_404(token)
    if error:
        return error
    if not item.payments.filter(reference=reference).exists():
        return Response({"detail": "Unknown payment reference."},
                        status=status.HTTP_404_NOT_FOUND)
    try:
        payment = gateways.verify(reference)
    except GATEWAY_ERRORS as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
    return Response({"reference": payment.reference, "status": payment.status})
