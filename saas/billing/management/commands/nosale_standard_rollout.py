"""Operator-only transition. Never called by CI, web routes or migrations."""
import re

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from billing.formula_checkout import FormulaQuoteUnavailable, prepare_standard_quote
from billing.models import (OwnerTariffOffer, PricingFormulaRevision, StandardFormulaSelection,
                            SubscriptionPayment, MarketplacePriceSelection, StandardTierOffer)
from billing.release_readiness import release_report
from billing.release_review import current_review
from billing.release_evidence import ROOT


class Command(BaseCommand):
    help = "Explicitly pilot, freeze or open an approved Standard revision. No bank or WB calls."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=("pilot", "freeze", "public"))
        parser.add_argument("--revision", type=int, required=True)
        parser.add_argument("--seller", type=int, action="append", default=[])
        parser.add_argument("--owner-decision", required=True, help="Redacted issue #12 approval comment")
        parser.add_argument("--apply", action="store_true", help="Without this flag only validate")

    @transaction.atomic
    def handle(self, *args, **opts):
        action, source = opts["action"], opts["owner_decision"]
        if not re.fullmatch(re.escape(ROOT + "issues/12#issuecomment-") + r"[1-9][0-9]{0,19}", source):
            raise CommandError("A specific owner decision on issue #12 is required")
        ids = sorted(set(opts["seller"]))
        if (action == "pilot") != bool(ids) or any(pk <= 0 or pk >= 2**63 for pk in ids):
            raise CommandError("Only pilot requires one or more seller IDs")
        offer = OwnerTariffOffer.objects.select_for_update().filter(slug="standard").first()
        row = StandardFormulaSelection.objects.select_for_update().filter(pk=1).first()
        if row and row.revision_id != opts["revision"]:
            raise CommandError("Unexpected current revision")
        if action != "pilot" and not row:
            raise CommandError("Pilot selection required first")
        if action != "freeze":
            if not offer or not offer.enabled or StandardTierOffer.objects.filter(published=True).exists():
                raise CommandError("Enabled Standard without published bands required")
            if not current_review(timezone.now()):
                raise CommandError("Current operator review and matching runtime required")
            policy = PricingFormulaRevision.objects.filter(pk=opts["revision"]).first()
            if not policy or not MarketplacePriceSelection.objects.select_for_update().filter(marketplace="wb").first():
                raise CommandError("Formula and selected WB tariff required")
            report = release_report()
            if action == "public":
                if not report["ready_for_owner_decision"] or not row.pilot_user_ids or row.public:
                    raise CommandError("Complete review and active pilot required")
                if source == row.approval_source:
                    raise CommandError("Public release needs a separate owner decision")
            else:
                if row and row.public:
                    raise CommandError("Freeze public sales first")
                needed = {"security", "owner", "wb", "offers", "bank_fiscal", "wb_secret", "wb_price_catalog"}
                if row and not row.pilot_user_ids:
                    # Frozen selections intentionally fail the presentation check.
                    from billing.access import capabilities_for_plan
                    if ("discount_guard" not in capabilities_for_plan("standard")
                            or OwnerTariffOffer.objects.filter(slug="smart", enabled=True).exists()):
                        raise CommandError("Standard Guard only")
                    needed.remove("offers")
                if not needed.issubset({c["id"] for c in report["checks"] if c["ok"]}):
                    raise CommandError("Technical pilot requirements incomplete")
                if get_user_model().objects.filter(pk__in=ids, is_active=True,
                        is_staff=False, is_superuser=False).count() != len(ids):
                    raise CommandError("Active sellers only")
                if SubscriptionPayment.objects.filter(user_id__in=ids, plan="standard",
                        status__in=("pending","failed"), link_expires_at__gt=timezone.now()).exists():
                    raise CommandError("Resolve outstanding invoices first")
                for pk in ids:
                    try:
                        prepare_standard_quote(pk, policy)
                    except FormulaQuoteUnavailable as exc:
                        raise CommandError("Pilot requires a complete current WB quote") from exc
        if not opts["apply"]:
            self.stdout.write("Validated only. No changes.")
            return
        if not row:
            row = StandardFormulaSelection(pk=1, revision_id=opts["revision"])
        row.public = action == "public"
        row.pilot_user_ids = ids
        row.approval_source = source
        row.save()
        self.stdout.write(f"Standard revision {row.revision_id}: {action}. Existing grants and invoices unchanged.")
