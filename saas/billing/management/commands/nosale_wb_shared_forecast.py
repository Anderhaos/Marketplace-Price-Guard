"""Operator-only read-only planning report; not a provider invoice."""
import json
from django.core.management.base import BaseCommand
from billing.shared_resource_forecast import service_forecast


class Command(BaseCommand):
    help = "Compute shared WB package planning cost and customer allocations."

    def handle(self, *args, **opts):
        self.stdout.write(json.dumps(service_forecast(), ensure_ascii=False, indent=2))
