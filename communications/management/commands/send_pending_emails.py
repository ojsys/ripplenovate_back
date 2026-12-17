"""Finish admin emails whose sending page was closed part-way.

Safe to run from cron every few minutes, e.g.:
    */5 * * * * cd ~/api && venv/bin/python manage.py send_pending_emails
"""
from django.core.management.base import BaseCommand

from communications import service
from communications.models import AdminEmail


class Command(BaseCommand):
    help = "Send any admin emails still waiting to go out."

    def handle(self, *args, **opts):
        waiting = AdminEmail.objects.filter(finished_at__isnull=True)
        for message in waiting:
            while True:
                try:
                    state = service.send_batch(message)
                except service.ComposeError as exc:
                    self.stdout.write(self.style.ERROR(f"{message.subject}: {exc}"))
                    return
                if state["done"]:
                    self.stdout.write(
                        f"{message.subject}: {state['sent']} sent, {state['failed']} failed")
                    break
