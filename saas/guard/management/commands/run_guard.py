import time
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from guard.monitor import run_due_checks
from guard.promotion_sync import run_due_promotion_checks
from guard.ozon_sync import run_due_ozon_checks
from billing.models import OwnerOperationsSettings
from billing.api_usage import purge_expired_attempts
from billing.budget_notices import queue_budget_notices, purge_budget_notices
from billing.wb_rate_gate import purge_expired as purge_expired_rate_windows
from django.db import DatabaseError
from guard.worker_health import mark_success
from guard.wb_inventory_scan import purge_expired_scans
from guard.wb_card_scan import purge_expired_card_scans
from guard.wb_token_notices import queue_token_notices


class Command(BaseCommand):
    help = "Run the Wildberries guard worker (one instance per SaaS deployment)"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        next_cleanup = 0
        while True:
            close_old_connections()
            if time.monotonic() >= next_cleanup:
                next_cleanup = time.monotonic() + 3600
                try:
                    purge_expired_attempts()
                except DatabaseError:
                    self.stderr.write("Marketplace usage retention failed")
                try:
                    purge_expired_rate_windows()
                except DatabaseError:
                    self.stderr.write("Marketplace rate-window retention failed")
                try:
                    purge_expired_scans()
                    purge_expired_card_scans()
                except DatabaseError:
                    self.stderr.write("WB inventory scan retention failed")
                try:
                    queue_budget_notices()
                    purge_budget_notices()
                    queue_token_notices()
                except DatabaseError:
                    self.stderr.write("WB API budget notices failed")
            try:
                count = run_due_checks()
                ozon_count = run_due_ozon_checks()
                run_due_promotion_checks()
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
