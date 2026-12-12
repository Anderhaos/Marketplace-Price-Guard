"""Preview, then explicitly cover bounded finalized historical exposure."""
import json
from django.core.management.base import BaseCommand, CommandError
from billing.opening_exposure import preview, cover


class Command(BaseCommand):
    help = "Preview conservative local legacy exposure. No WB calls or budget activation."

    def add_arguments(self, parser):
        parser.add_argument("--apply-fingerprint", default=None,
            help="Apply the exact reviewed preview fingerprint; otherwise read-only.")

    def handle(self, *args, **opts):
        try:
            result = cover(fingerprint=opts["apply_fingerprint"]) if opts["apply_fingerprint"] is not None else preview()
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(result, ensure_ascii=False, indent=2))
