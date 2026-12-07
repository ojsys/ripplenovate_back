"""The invoice as a PDF, for emailing to whoever is paying it.

Built with fpdf2 because it is pure Python: the platform deploys to shared
hosting where a library that needs a compiler or system fonts (WeasyPrint,
anything wrapping wkhtmltopdf) is a deployment problem rather than a feature.

It carries the same figures as the invoice screen, from the same function —
`paystack.quote_breakdown` — so the PDF can never quote a different total from
the one the payment link will actually charge.
"""
from django.utils import timezone
from fpdf import FPDF

from ripple.mailer import brand_name

from . import paystack

INK = (20, 20, 20)
MUTED = (110, 110, 105)
RULE = (225, 222, 215)
GREEN = (22, 122, 84)


def _latin(text):
    """The core PDF fonts are Latin-1. Swap the usual typographic suspects and
    drop anything else rather than failing to render an invoice over a curly
    quote in a project title."""
    swaps = {"‘": "'", "’": "'", "“": '"', "”": '"',
             "–": "-", "—": "-", "…": "...", " ": " ",
             "→": "->", "·": "-", "₦": "NGN "}
    text = "".join(swaps.get(ch, ch) for ch in str(text or ""))
    return text.encode("latin-1", "replace").decode("latin-1")


def _usd(value):
    return "${:,.2f}".format(value or 0)


def _bill_from(project):
    org = getattr(project, "organisation", None)
    return (getattr(org, "name", "") or project.company
            or project.client.full_name or project.client.email)


def render(project, share=None):
    """PDF bytes for the project's quote."""
    from django.conf import settings

    breakdown = paystack.quote_breakdown(project)
    currency, amount_subunit = paystack.charge_amount(breakdown["total_usd"])
    issued = timezone.localdate()

    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_margins(18, 18, 18)
    pdf.add_page()
    width = pdf.w - pdf.l_margin - pdf.r_margin

    # Header: brand on the left, "INVOICE" on the right.
    pdf.set_text_color(*INK)
    pdf.set_font("Helvetica", "B", 18)
    pdf.cell(width / 2, 10, _latin(brand_name()))
    pdf.set_font("Helvetica", "B", 22)
    pdf.cell(width / 2, 10, "INVOICE", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(*MUTED)
    pdf.cell(width / 2, 6, "")
    pdf.cell(width / 2, 6, _latin(f"No. {project.code}"), align="R",
             new_x="LMARGIN", new_y="NEXT")
    pdf.cell(width / 2, 6, "")
    pdf.cell(width / 2, 6, f"Issued {issued:%d %b %Y}", align="R",
             new_x="LMARGIN", new_y="NEXT")
    pdf.ln(8)

    # Parties.
    col = width / 2
    y = pdf.get_y()
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(col, 5, "BILL TO", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 11)
    pdf.set_text_color(*INK)
    if share and share.payer_name:
        pdf.cell(col, 6, _latin(share.payer_name), new_x="LMARGIN", new_y="NEXT")
    if share:
        pdf.cell(col, 6, _latin(share.payer_email), new_x="LMARGIN", new_y="NEXT")
    else:
        pdf.cell(col, 6, _latin(_bill_from(project)), new_x="LMARGIN", new_y="NEXT")
    bottom = pdf.get_y()

    pdf.set_xy(pdf.l_margin + col, y)
    pdf.set_text_color(*MUTED)
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(col, 5, "ON BEHALF OF" if share else "PROJECT", align="R",
             new_x="LEFT", new_y="NEXT")
    pdf.set_font("Helvetica", "", 11)
    pdf.set_text_color(*INK)
    pdf.cell(col, 6, _latin(_bill_from(project) if share else project.code),
             align="R", new_x="LEFT", new_y="NEXT")
    pdf.set_y(max(bottom, pdf.get_y()) + 10)

    # Line items.
    pdf.set_draw_color(*RULE)
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(*MUTED)
    pdf.cell(width * 0.75, 8, "DESCRIPTION", border="B")
    pdf.cell(width * 0.25, 8, "AMOUNT (USD)", border="B", align="R",
             new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    pdf.set_text_color(*INK)
    pdf.set_font("Helvetica", "B", 11)
    top = pdf.get_y()
    pdf.multi_cell(width * 0.75, 6, _latin(project.title),
                   new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9.5)
    pdf.set_text_color(*MUTED)
    pdf.multi_cell(width * 0.75, 5,
                   _latin(f"{project.category} - fixed-scope delivery ({project.code})"),
                   new_x="LMARGIN", new_y="NEXT")
    end = pdf.get_y()
    pdf.set_xy(pdf.l_margin + width * 0.75, top)
    pdf.set_font("Helvetica", "", 11)
    pdf.set_text_color(*INK)
    pdf.cell(width * 0.25, 6, _usd(breakdown["subtotal_usd"]), align="R")
    pdf.set_y(end + 4)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + width, pdf.get_y())
    pdf.ln(4)

    # Totals.
    def total_row(label, value, bold=False):
        pdf.set_font("Helvetica", "B" if bold else "", 12 if bold else 10.5)
        pdf.set_text_color(*(INK if bold else MUTED))
        pdf.cell(width * 0.75, 7, label, align="R")
        pdf.set_text_color(*INK)
        pdf.cell(width * 0.25, 7, value, align="R", new_x="LMARGIN", new_y="NEXT")

    total_row("Subtotal", _usd(breakdown["subtotal_usd"]))
    total_row(f"Transaction fee ({settings.PAYSTACK_FEE_PERCENT}%)",
              _usd(breakdown["fee_usd"]))
    pdf.ln(1)
    total_row("Total due", _usd(breakdown["total_usd"]), bold=True)
    if currency == "NGN":
        naira = amount_subunit / 100
        pdf.set_font("Helvetica", "", 9.5)
        pdf.set_text_color(*MUTED)
        pdf.cell(width, 6,
                 f"Charged as NGN {naira:,.2f} at NGN {paystack.usd_to_ngn_rate():,.2f}/$",
                 align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(10)

    # How to pay.
    if share:
        url = f"{settings.FRONTEND_URL.rstrip('/')}/invoice/{share.token}"
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_text_color(*INK)
        pdf.cell(width, 7, "How to pay", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        pdf.set_text_color(*MUTED)
        pdf.multi_cell(width, 5.5,
                       "Pay online by card or bank in a minute - no account needed. "
                       "Open the secure payment link:",
                       new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(*GREEN)
        pdf.set_font("Helvetica", "U", 10)
        pdf.multi_cell(width, 5.5, url, link=url, new_x="LMARGIN", new_y="NEXT")
        if share.note:
            pdf.ln(4)
            pdf.set_font("Helvetica", "B", 10)
            pdf.set_text_color(*INK)
            pdf.cell(width, 6, "Note", new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", "", 10)
            pdf.set_text_color(*MUTED)
            pdf.multi_cell(width, 5.5, _latin(share.note),
                           new_x="LMARGIN", new_y="NEXT")

    return bytes(pdf.output())


def filename(project):
    return f"Invoice-{project.code}.pdf"
