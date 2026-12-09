"""Send a test email from the server and print exactly what happened.

    python manage.py send_test_email you@example.com
    python manage.py send_test_email you@example.com --invoice
    python manage.py send_test_email you@example.com --invoice --project 42
"""
from django.core.management.base import BaseCommand

from ripple import email_check


class Command(BaseCommand):
    help = "Send a test email (or a test invoice email with PDF) and report the result."

    def add_arguments(self, parser):
        parser.add_argument("to")
        parser.add_argument("--invoice", action="store_true",
                            help="Send the outside-payer invoice email with its PDF.")
        parser.add_argument("--project", type=int, default=None,
                            help="Project id to build the sample invoice from.")

    def handle(self, *args, **opts):
        result = email_check.send_test(
            opts["to"], kind="invoice" if opts["invoice"] else "basic",
            project_id=opts["project"])
        self.stdout.write("Email settings in use:")
        for key, value in result["config"].items():
            self.stdout.write(f"  {key:13} {value}")
        for note in result["warnings"]:
            self.stdout.write(self.style.WARNING(f"! {note}"))
        line = f"{result.get('detail', '')} ({result.get('seconds', 0)}s)"
        self.stdout.write(self.style.SUCCESS(f"OK: {line}") if result["ok"]
                          else self.style.ERROR(f"FAILED: {line}"))
