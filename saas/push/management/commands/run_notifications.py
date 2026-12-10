import time

from django.core.management.base import BaseCommand
from django.db import DatabaseError, close_old_connections
from billing.volume_notices import queue_paid_volume_notices

from push.service import process_notification_cycle
from billing.models import OwnerOperationsSettings
from guard.worker_health import mark_success


class Command(BaseCommand):
    help = "Run independent Push/outbox/daily-digest worker"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        next_volume_scan = 0
        while True:
            close_old_connections()
            if time.monotonic() >= next_volume_scan:
                next_volume_scan = time.monotonic() + 3600
                try:
                    queue_paid_volume_notices()
                except DatabaseError:
                    # Billing notifications never pause normal push delivery.
                    self.stderr.write("Paid volume notice scan failed")
            try:
                result = process_notification_cycle()
            except Exception as error:
                # Delivery errors must not affect marketplace worker.
                self.stderr.write(f"Push worker cycle failed: {type(error).__name__}")
                if options["once"]:
                    raise
            else:
                mark_success("notifications")
                if options["once"]:
                    self.stdout.write(str(result))
                    return
            if options["once"]:
                return
            policy = OwnerOperationsSettings.runtime()
            seconds = policy.notifications_poll_seconds if policy is not None else 30
            time.sleep(max(15, min(300, seconds)))
