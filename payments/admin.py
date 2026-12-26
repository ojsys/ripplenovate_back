import secrets

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from . import earnings as earnings_service
from . import grey, notifications, transfers
from .models import (
    Earning,
    GreyInflow,
    GreyReceivingAccount,
    GreySettings,
    InvoiceShare,
    Payment,
    Refund,
    ReserveEntry,
    Withdrawal,
)
from .secret_box import mask


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("reference", "project", "gateway", "usd_total", "amount_subunit", "currency", "usd_to_ngn_rate", "status", "paid_at", "created_at")
    list_filter = ("status", "gateway", "currency")
    search_fields = ("reference", "project__code", "project__title")
    readonly_fields = ("created_at", "paid_at", "raw", "usd_to_ngn_rate")
    date_hierarchy = "created_at"


@admin.register(Earning)
class EarningAdmin(admin.ModelAdmin):
    """Read-only: rows are written by the delivery lifecycle, never by hand."""

    list_display = ("user", "project", "kind", "share_percent", "amount_usd", "created_at")
    list_filter = ("kind",)
    search_fields = ("user__email", "user__full_name", "project__code", "project__title")
    date_hierarchy = "created_at"

    def has_add_permission(self, request):
        return False

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]


@admin.register(Withdrawal)
class WithdrawalAdmin(admin.ModelAdmin):
    list_display = ("reference", "user", "amount_usd", "currency", "provider", "status",
                    "bank_name", "masked_account", "transfer_reference",
                    "created_at", "processed_at")
    list_filter = ("status", "provider", "currency")
    search_fields = ("reference", "user__email", "user__full_name", "bank_account_number",
                     "transfer_reference")
    readonly_fields = ("reference", "user", "amount_usd", "currency", "amount_subunit",
                       "usd_to_ngn_rate", "bank_name", "bank_code", "bank_account_number",
                       "bank_account_name", "recipient_code", "transfer_code",
                       "transfer_reference", "transfer_raw", "failure_reason",
                       "provider", "payout_corridor", "beneficiary",
                       "destination_currency", "destination_amount", "provider_fee",
                       "processed_by", "processed_at", "created_at")
    date_hierarchy = "created_at"
    actions = ("send_payout", "mark_paid_manually", "mark_rejected", "recheck_with_provider")

    @admin.display(description="Account")
    def masked_account(self, obj):
        return obj.masked_account

    def _settle_selected(self, request, queryset, status, manual=False, verb=None):
        settled, skipped = 0, []
        for withdrawal in queryset:
            try:
                earnings_service.settle(withdrawal, status, request.user, manual=manual)
            except earnings_service.WithdrawalError as exc:
                skipped.append(f"{withdrawal.reference}: {exc}")
                continue
            if withdrawal.status != Withdrawal.Status.PROCESSING:
                notifications.notify_withdrawal_settled(withdrawal)
            settled += 1
        if settled:
            self.message_user(request, f"{settled} payout(s) {verb or status}.")
        for problem in skipped:
            self.message_user(request, problem, level=messages.WARNING)

    @admin.action(description="Approve & send payout via Paystack or Grey (moves money)")
    def send_payout(self, request, queryset):
        self._settle_selected(request, queryset, Withdrawal.Status.PAID,
                              verb="sent")

    @admin.action(description="Record as paid manually (no transfer sent)")
    def mark_paid_manually(self, request, queryset):
        self._settle_selected(request, queryset, Withdrawal.Status.PAID, manual=True,
                              verb="recorded as paid")

    @admin.action(description="Reject selected payouts (frees up the funds)")
    def mark_rejected(self, request, queryset):
        self._settle_selected(request, queryset, Withdrawal.Status.REJECTED,
                              verb="rejected")

    @admin.action(description="Re-check status with Paystack / Grey")
    def recheck_with_provider(self, request, queryset):
        checked, problems = 0, []
        for withdrawal in queryset:
            try:
                transfers.verify(withdrawal)
            except transfers.payout_errors() as exc:
                problems.append(f"{withdrawal.reference}: {exc}")
                continue
            checked += 1
        if checked:
            self.message_user(request, f"{checked} payout(s) re-checked.")
        for problem in problems:
            self.message_user(request, problem, level=messages.WARNING)


@admin.register(Refund)
class RefundAdmin(admin.ModelAdmin):
    list_display = ("project", "amount_usd", "status", "requested_by",
                    "funded_from_reserve_usd", "absorbed_usd", "created_at")
    list_filter = ("status", "settled_manually")
    search_fields = ("project__code", "project__title", "reason")
    readonly_fields = ("funded_from_held_usd", "funded_from_reserve_usd",
                       "absorbed_usd", "gateway", "gateway_reference",
                       "gateway_raw", "processed_at", "created_at")


@admin.register(ReserveEntry)
class ReserveEntryAdmin(admin.ModelAdmin):
    """Read-only. The reserve is a ledger; a ledger you can edit isn't one."""

    list_display = ("created_at", "kind", "amount_usd", "project", "note")
    list_filter = ("kind",)
    search_fields = ("project__code", "note")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(InvoiceShare)
class InvoiceShareAdmin(admin.ModelAdmin):
    list_display = ("project", "payer_email", "payer_name", "sent_by",
                    "created_at", "last_sent_at", "revoked_at")
    search_fields = ("project__code", "payer_email", "payer_name")
    readonly_fields = ("token", "created_at")
    raw_id_fields = ("project", "sent_by")


# ---------------------------------------------------------------------------
# Grey — API keys and incoming transfers. Superusers only: these move money.
# ---------------------------------------------------------------------------

class _SuperuserOnly:
    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_add_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_superuser


class GreySettingsForm(forms.ModelForm):
    """Secrets are write-only. Blank keeps what's saved, so the form never needs
    to send a key back to the browser to round-trip it."""

    secret_key = forms.CharField(
        label="Secret key", required=False, strip=True,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "off"}),
        help_text="Starts with gbsk_. Leave blank to keep the saved key.")
    webhook_secret = forms.CharField(
        label="Webhook secret", required=False, strip=True,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "off"}),
        help_text="The secret you entered when creating the webhook in the Grey "
                  "dashboard. Leave blank to keep the saved one, or tick "
                  "'Generate a new webhook secret' below.")
    generate_webhook_secret = forms.BooleanField(
        label="Generate a new webhook secret", required=False,
        help_text="Creates a strong random secret and shows it once after saving, "
                  "for you to paste into the Grey dashboard.")
    clear_secret_key = forms.BooleanField(label="Remove the saved secret key",
                                          required=False)

    class Meta:
        model = GreySettings
        fields = ("enabled", "environment", "public_key", "collections_enabled",
                  "collection_fee_percent", "auto_match_inflows", "payouts_enabled")

    def clean_public_key(self):
        value = (self.cleaned_data.get("public_key") or "").strip()
        if value and not value.startswith("gbpk_"):
            raise forms.ValidationError("A Grey public key starts with gbpk_.")
        return value

    def clean_secret_key(self):
        value = self.cleaned_data.get("secret_key") or ""
        if value and not value.startswith("gbsk_"):
            raise forms.ValidationError(
                "A Grey secret key starts with gbsk_. Check you didn't paste the "
                "public key here.")
        return value

    def clean(self):
        data = super().clean()
        has_secret = bool(data.get("secret_key")) or (
            bool(self.instance.secret_key) and not data.get("clear_secret_key")
        ) or bool(settings.GREY_SECRET_KEY)
        if data.get("enabled") and not has_secret:
            self.add_error("secret_key", "Grey can't be switched on without a secret key.")
        return data


class GreyReceivingAccountInline(admin.StackedInline):
    model = GreyReceivingAccount
    extra = 0
    fields = (("currency", "is_active"), ("account_name", "bank_name"),
              ("account_number", "routing_number"), ("iban", "swift_code", "sort_code"),
              "bank_address", "notes")
    verbose_name = "Receiving account (shown to clients on invoices)"
    verbose_name_plural = "Receiving accounts (shown to clients on invoices)"


@admin.register(GreySettings)
class GreySettingsAdmin(_SuperuserOnly, admin.ModelAdmin):
    form = GreySettingsForm
    inlines = [GreyReceivingAccountInline]
    change_form_template = "admin/payments/greysettings/change_form.html"
    readonly_fields = ("live_status", "saved_secret_key", "saved_webhook_secret",
                       "webhook_url", "connection_status", "updated_at")
    fieldsets = (
        ("What clients and experts see right now", {"fields": ("live_status",)}),
        ("Connection", {
            "fields": ("enabled", "environment", "public_key",
                       "saved_secret_key", "secret_key", "clear_secret_key",
                       "connection_status"),
            "description": "From the Grey dashboard → Integrations → API keys. Use "
                           "sandbox keys with Sandbox and live keys with Production. "
                           "The secret key is stored encrypted and never shown again.",
        }),
        ("Webhook", {
            "fields": ("webhook_url", "saved_webhook_secret", "webhook_secret",
                       "generate_webhook_secret"),
            "description": "In the Grey dashboard, create a webhook for the URL below "
                           "with the events transaction.received, "
                           "transaction.success, transaction.failed and "
                           "transaction.created, using the same secret as here. "
                           "Without it, no bank transfer can be confirmed.",
        }),
        ("International collections", {
            "fields": ("collections_enabled", "collection_fee_percent",
                       "auto_match_inflows"),
            "description": "Grey has no card checkout. Clients pay by bank transfer "
                           "into one of the receiving accounts below, quoting the "
                           "invoice's payment reference. Each deposit appears under "
                           "Incoming Grey transfers.",
        }),
        ("Payouts", {"fields": ("payouts_enabled",)}),
        (None, {"fields": ("updated_at",)}),
    )

    def changelist_view(self, request, extra_context=None):
        # A singleton: go straight to the one row.
        obj = GreySettings.load()
        return HttpResponseRedirect(
            reverse("admin:payments_greysettings_change", args=[obj.pk]))

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="Status")
    def live_status(self, obj):
        """Whether each Grey feature is live on the site, and if not, why.

        Reads the same config() the invoice and payout screens use. A missing
        piece otherwise just hides the option with no explanation.
        """
        cfg = grey.config()
        collect_missing = [label for ok, label in (
            (cfg.enabled, "tick 'Grey enabled'"),
            (cfg.collections_enabled, "tick 'Offer international bank transfer on invoices'"),
            (bool(cfg.accounts), "add an active receiving account (bottom of this page)"),
            (bool(cfg.webhook_secret), "save a webhook secret ('Generate a new webhook secret')"),
        ) if not ok]
        payout_missing = [label for ok, label in (
            (cfg.enabled, "tick 'Grey enabled'"),
            (bool(cfg.secret_key), "save the secret key"),
            (cfg.payouts_enabled, "tick 'Send payouts through Grey'"),
        ) if not ok]

        def line(name, missing):
            if not missing:
                return format_html('<div><b style="color:#15803d">✓ {}: live</b></div>', name)
            return format_html('<div><b style="color:#b91c1c">✗ {}: hidden</b>. To turn it on: {}</div>',
                               name, "; ".join(missing))

        return format_html("{}{}", line("Bank transfer on invoices", collect_missing),
                           line("Payouts outside Nigeria", payout_missing))

    @admin.display(description="Saved secret key")
    def saved_secret_key(self, obj):
        if obj.secret_key:
            return mask(obj.secret_key)
        if settings.GREY_SECRET_KEY:
            return f"{mask(settings.GREY_SECRET_KEY)} (from .env)"
        return "Not set"

    @admin.display(description="Saved webhook secret")
    def saved_webhook_secret(self, obj):
        if obj.webhook_secret:
            return mask(obj.webhook_secret)
        if settings.GREY_WEBHOOK_SECRET:
            return f"{mask(settings.GREY_WEBHOOK_SECRET)} (from .env)"
        return "Not set"

    @admin.display(description="Webhook URL (paste into Grey)")
    def webhook_url(self, obj):
        base = getattr(settings, "BACKEND_URL", "") or ""
        path = "/api/grey/webhook"
        if not base and getattr(self, "_request", None):
            return self._request.build_absolute_uri(path)
        return f"{base.rstrip('/')}{path}" if base else path

    @admin.display(description="Connection")
    def connection_status(self, obj):
        if not obj.last_checked_at:
            return "Not tested yet. Use 'Save and test connection'."
        colour = "#15803d" if obj.last_check_ok else "#b91c1c"
        when = timezone.localtime(obj.last_checked_at).strftime("%d %b %Y %H:%M")
        return format_html('<span style="color:{}">{}</span> <small>({})</small>',
                           colour, obj.last_check_message, when)

    def get_form(self, request, obj=None, **kwargs):
        self._request = request
        return super().get_form(request, obj, **kwargs)

    def save_model(self, request, obj, form, change):
        data = form.cleaned_data
        fields = []
        if data.get("clear_secret_key"):
            obj.secret_key = ""
            fields.append("secret key removed")
        elif data.get("secret_key"):
            obj.secret_key = data["secret_key"]
            fields.append("secret key")
        generated = None
        if data.get("generate_webhook_secret"):
            generated = secrets.token_urlsafe(32)
            obj.webhook_secret = generated
            fields.append("webhook secret (generated)")
        elif data.get("webhook_secret"):
            obj.webhook_secret = data["webhook_secret"]
            fields.append("webhook secret")
        super().save_model(request, obj, form, change)
        if fields:
            # Which secrets changed and who changed them. Never the values.
            self.log_change(request, obj, f"Updated {', '.join(fields)}.")
        if generated:
            self.message_user(
                request,
                format_html("New webhook secret (shown once, so copy it now into the Grey "
                            "dashboard): <code>{}</code>", generated),
                level=messages.WARNING)

    def response_change(self, request, obj):
        if "_test_connection" in request.POST:
            self._test(request, obj)
            return HttpResponseRedirect(request.path)
        return super().response_change(request, obj)

    def _test(self, request, obj):
        cfg = grey.config()
        cfg.enabled = True  # test the keys even before switching Grey on
        ok, message = grey.check_connection(cfg=cfg)
        obj.last_checked_at = timezone.now()
        obj.last_check_ok = ok
        obj.last_check_message = message[:500]
        obj.save(update_fields=["last_checked_at", "last_check_ok", "last_check_message"])
        self.message_user(request, f"Grey: {message}",
                          level=messages.SUCCESS if ok else messages.ERROR)


class GreyInflowForm(forms.ModelForm):
    match_reference = forms.CharField(
        label="Match to payment reference", required=False,
        help_text="The invoice's payment reference (e.g. RIL-7F3K2M9Q). Saving "
                  "marks that invoice paid. Leave blank to keep this unmatched.")

    class Meta:
        model = GreyInflow
        fields = ("match_note",)

    def clean_match_reference(self):
        ref = (self.cleaned_data.get("match_reference") or "").strip().upper()
        if not ref:
            return None
        payment = Payment.objects.filter(reference=ref, gateway=grey.NAME).first()
        if not payment:
            raise forms.ValidationError("No bank-transfer payment has that reference.")
        if payment.status == Payment.Status.SUCCESS:
            raise forms.ValidationError(f"{ref} is already paid.")
        return payment


@admin.register(GreyInflow)
class GreyInflowAdmin(_SuperuserOnly, admin.ModelAdmin):
    form = GreyInflowForm
    list_display = ("received_at", "amount_display", "sender_name", "status",
                    "suggestion", "payment")
    list_filter = ("status", "currency")
    search_fields = ("transaction_id", "transaction_reference", "sender_name",
                     "payment__reference", "payment__project__code")
    readonly_fields = ("transaction_id", "transaction_reference", "amount", "currency",
                       "sender_name", "sender", "received_at", "status", "payment",
                       "suggested_payment_link", "matched_by", "matched_at", "raw",
                       "created_at")
    fields = ("status", "amount", "currency", "sender_name", "sender", "received_at",
              "suggested_payment_link", "match_note", "match_reference", "payment",
              "matched_by", "matched_at", "transaction_id", "transaction_reference",
              "raw", "created_at")
    actions = ("match_suggested", "mark_ignored")

    def has_add_permission(self, request, obj=None):
        return False  # only Grey creates these

    def has_delete_permission(self, request, obj=None):
        return False  # a record of money received

    @admin.display(description="Amount", ordering="amount")
    def amount_display(self, obj):
        return f"{obj.currency} {obj.amount:,.2f}"

    @admin.display(description="Suggested invoice")
    def suggestion(self, obj):
        p = obj.suggested_payment
        if not p or obj.status != GreyInflow.Status.UNMATCHED:
            return "—"
        return (f"{p.reference} · {p.project.code} · "
                f"{p.currency} {p.amount_subunit / 100:,.2f}")

    @admin.display(description="Suggested invoice")
    def suggested_payment_link(self, obj):
        p = obj.suggested_payment
        if not p:
            return obj.match_note or "—"
        return format_html("{} · {} · {} {:,.2f}<br><small>{}</small>",
                           p.reference, p.project.code, p.currency,
                           p.amount_subunit / 100, obj.match_note)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        payment = form.cleaned_data.get("match_reference")
        if payment:
            try:
                grey.match(obj, payment, actor=request.user,
                           note=f"Matched by {request.user.email}.")
            except grey.MatchError as exc:
                self.message_user(request, str(exc), level=messages.ERROR)
                return
            self.message_user(request, f"Matched. {payment.project.code} is marked paid.")

    @admin.action(description="Match to the suggested invoice (marks it paid)")
    def match_suggested(self, request, queryset):
        done, problems = 0, []
        for inflow in queryset.filter(status=GreyInflow.Status.UNMATCHED):
            if not inflow.suggested_payment:
                problems.append(f"{inflow}: no suggestion, so match it by reference.")
                continue
            try:
                grey.match(inflow, inflow.suggested_payment, actor=request.user,
                           note=f"Suggestion confirmed by {request.user.email}.")
                done += 1
            except grey.MatchError as exc:
                problems.append(f"{inflow}: {exc}")
        if done:
            self.message_user(request, f"{done} transfer(s) matched and invoices marked paid.")
        for problem in problems:
            self.message_user(request, problem, level=messages.WARNING)

    @admin.action(description="Ignore (not an invoice payment)")
    def mark_ignored(self, request, queryset):
        n = queryset.filter(status=GreyInflow.Status.UNMATCHED).update(
            status=GreyInflow.Status.IGNORED, matched_by=request.user,
            matched_at=timezone.now())
        self.message_user(request, f"{n} transfer(s) ignored.")
