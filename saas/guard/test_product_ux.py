from datetime import timedelta
from django.test import SimpleTestCase
from django.utils import timezone
from .promotion_presentation import build_promotion_presentation


class ProductUXPresentationTests(SimpleTestCase):
    def test_attention_includes_candidates_but_not_finished_campaigns(self):
        now=timezone.now()
        def campaign(n, end):
            return {"id": n, "type":"regular",
                    "starts_at":(now-timedelta(days=2)).isoformat(),
                    "ends_at":end.isoformat(),
                    "candidates":{"matched":[{"nm_id":n,"decrease":True}]}}
        rows=[campaign(1,now+timedelta(days=1)),campaign(2,now-timedelta(days=1))]
        result=build_promotion_presentation(rows,at=now,selected_filter="attention")
        self.assertEqual([x["id"] for x in result["promotion_cards"]],[1])
        self.assertEqual(result["promotion_attention_count"],1)
        self.assertEqual(result["promotion_eligible_count"],1)
        self.assertEqual(result["promotion_current_participating"],0)

    def test_campaign_risk_compares_only_owned_product_rules(self):
        from types import SimpleNamespace
        now=timezone.now()
        own=SimpleNamespace(nm_id=1,currency="RUB",allowed_discount=10,price_floor_rub=800)
        row={"id":1,"type":"regular","starts_at":(now-timedelta(hours=1)).isoformat(),
             "ends_at":(now+timedelta(days=1)).isoformat(),
             "candidates":{"matched":[{"nm_id":1,"planned":"750","currency":"RUB","plan_discount":25},
                                      {"nm_id":999,"planned":"100","currency":"RUB","plan_discount":90}]}}
        result=build_promotion_presentation([row],at=now,products=[own],selected_filter="attention")
        self.assertEqual(result["promotion_attention_count"],1)
        self.assertEqual(result["promotion_cards"][0]["policy_violations"],1)
