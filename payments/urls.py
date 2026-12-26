from django.urls import path

from . import views

urlpatterns = [
    path("projects/<int:pk>/invoice", views.invoice),
    path("projects/<int:pk>/invoice.pdf", views.invoice_pdf_download),
    path("projects/<int:pk>/invoice/shares", views.invoice_shares),
    path("invoice-shares/<int:pk>/resend", views.resend_invoice_share),
    path("invoice-shares/<int:pk>/revoke", views.revoke_invoice_share),
    # Public: the emailed payment link. No sign-in.
    path("public/invoices/<str:token>", views.public_invoice),
    path("public/invoices/<str:token>/pdf", views.public_invoice_pdf),
    path("public/invoices/<str:token>/pay", views.public_initialize_payment),
    path("public/invoices/<str:token>/verify/<str:reference>", views.public_verify_payment),
    path("projects/<int:pk>/pay/initialize", views.initialize_payment),
    path("change-orders/<int:pk>/pay/initialize", views.initialize_change_order_payment),
    path("payments/verify/<str:reference>", views.verify_payment),
    path("earnings", views.earnings),
    path("payouts/account", views.payout_account),
    path("payouts/banks", views.payout_banks),
    path("payouts/resolve", views.resolve_account),
    path("payouts/grey/corridors", views.grey_payout_corridors),
    path("projects/<int:pk>/refunds", views.project_refunds),
    path("refunds/<int:pk>/decide", views.decide_refund),
    path("refunds/queue", views.refund_queue),
    path("withdrawals", views.create_withdrawal),
    path("withdrawals/<int:pk>/settle", views.settle_withdrawal),
    path("withdrawals/<int:pk>/sync", views.sync_withdrawal),
    path("withdrawals/<int:pk>/finalize", views.finalize_withdrawal),
    path("paystack/webhook", views.paystack_webhook),
    path("stripe/webhook", views.stripe_webhook),
    path("grey/webhook", views.grey_webhook),
]
