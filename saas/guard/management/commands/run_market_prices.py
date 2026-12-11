import time
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from guard.market_price import run_due

class Command(BaseCommand):
    help = "Independent optional WBCON market-data worker"
    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
    def handle(self, *args, **opts):
        while True:
            close_old_connections()
            try:
                run_due()
            except Exception as exc:
                self.stderr.write("Market price cycle failed: "+type(exc).__name__)
                if opts["once"]:
                    raise
            if opts["once"]:
                return
            time.sleep(10)
