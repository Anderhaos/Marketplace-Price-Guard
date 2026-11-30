import time
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from guard.monitor import run_due_checks
from guard.ozon_sync import run_due_ozon_checks
from billing.models import OwnerOperationsSettings
from guard.worker_health import mark_success


class Command(BaseCommand):
    help = "Run the Wildberries guard worker (one instance per SaaS deployment)"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            try:
                count = run_due_checks()
                ozon_count = run_due_ozon_checks()
            except Exception as error:
                self.stderr.write(f"WB guard cycle failed: {type(error).__name__}")
                if options["once"]:
                    raise
            else:
                mark_success("guard")
                if options["once"]:
                    self.stdout.write(f"Processed WB: {count}; Ozon: {ozon_count}")
                    return
            # Owner changes this in PostgreSQL; next loop uses new interval.
            policy = OwnerOperationsSettings.runtime()
            seconds = policy.guard_poll_seconds if policy is not None else 10
            time.sleep(max(5, min(60, seconds)))
