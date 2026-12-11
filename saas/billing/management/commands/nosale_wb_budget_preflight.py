"""Operator-only CLI, read-only; never calls marketplaces or payment providers."""
import json
from django.core.management.base import BaseCommand, CommandError
from billing.budget_preflight import opening_report
from billing.models import OwnerAPIBudgetPolicy


class Command(BaseCommand):
    help = "Check local WB opening exposure before budget activation (not provider settlement)."

    def add_arguments(self, parser):
        parser.add_argument("--require-local-ready", action="store_true")

    def handle(self, *args, **opts):
        report = opening_report(OwnerAPIBudgetPolicy.objects.filter(pk=1).first())
        self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))
        if opts["require_local_ready"] and not report["ready_local"]:
            raise CommandError("WB budget opening evidence or headroom incomplete")
