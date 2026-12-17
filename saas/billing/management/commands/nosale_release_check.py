"""Read-only commercial release checker; never calls WB, Tochka or AI."""
import json
from django.core.management.base import BaseCommand, CommandError
from billing.release_readiness import release_report

class Command(BaseCommand):
    help = "Report release blockers without modifying products, money, AI or seller data."

    def add_arguments(self, parser):
        parser.add_argument("--json", action="store_true", dest="as_json")
        parser.add_argument("--scope", choices=("standard","smart"), default="standard")
        parser.add_argument("--require-public-go", action="store_true")
        parser.add_argument("--require-ready-for-owner", action="store_true",
            help="Require all scoped evidence and technical checks; does not authorize launch.")

    def handle(self, *args, **opts):
        if opts["scope"]=="smart":
            from billing.smart_readiness import smart_report
            report=smart_report()
        else:
            report = release_report()
        if opts["as_json"]:
            self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            self.stdout.write(f"NoSale: {report['decision']}")
            self.stdout.write(f"Current product: {report['scope']}")
            for check in report["checks"]:
                self.stdout.write(
                    f"{'PASS' if check['ok'] else 'BLOCK'} "
                    f"{check['id']}: {check['evidence']}"
                )
            for proof in report["external_evidence"]:
                status={"historical_pass":"HISTORICAL PASS","partial":"PARTIAL / PROOF REQUIRED",
                    "operator_attested":"OPERATOR ATTESTED", "owner_attested":"OWNER ATTESTED", "withdrawn":"WITHDRAWN", "scope_changed":"SCOPE CHANGED / PROOF REQUIRED"}.get(proof.get("status"),"PROOF REQUIRED")
                self.stdout.write(f"{status} {proof['id']}: {proof['requirement']}")
                receipt=proof.get("receipt")
                if receipt:
                    self.stdout.write(f"  {receipt['date']} / {receipt['scope']}: {receipt['summary']} ({receipt['source']})")
            if "historical_observations" in report:
                self.stdout.write("Historical observations: "+json.dumps(report["historical_observations"]))
                self.stdout.write(f"Ready for separate owner decision: {report['ready_for_owner_decision']}")
            self.stdout.write("Public sale is NOT approved by this read-only check; separate owner decision required.")
        if opts["require_ready_for_owner"] and not report.get("ready_for_owner_decision",False):
            raise CommandError("Release evidence is not complete for owner decision")
        if opts["require_public_go"] and not report["public_go"]:
            raise CommandError("Public release not authorized by read-only diagnostics")
