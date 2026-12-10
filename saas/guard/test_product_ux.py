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

    def test_v10_cohort_shows_owned_saved_evidence_only(self):
        from types import SimpleNamespace
        own=SimpleNamespace(nm_id=1,currency="RUB",allowed_discount=10,price_floor_rub=800,title="Owned",vendor_code="SKU")
        row={"id":1,"type":"regular","candidates":{"matched":[
            {"nm_id":1,"planned":"750","currency":"RUB","plan_discount":25},
            {"nm_id":999,"planned":"100","currency":"RUB","plan_discount":90}]}}
        item=build_promotion_presentation([row],products=[own])["promotion_cards"][0]
        self.assertEqual(item["cohorts"][0]["count"],1)
        self.assertEqual(item["cohorts"][0]["rows"][0]["policy"],"violates")
        row["type"]="auto"
        self.assertEqual(build_promotion_presentation([row],products=[own])["promotion_cards"][0]["cohorts"],[])

    def test_v10_bidirectional_sort_keeps_unknown_prices_last(self):
        from types import SimpleNamespace
        from .views import _sort_dashboard_products
        def p(n, price):
            return SimpleNamespace(nm_id=n,discounted_price=price,price=price)
        products=[p(3,None),p(2,100),p(1,200)]
        self.assertEqual([x.nm_id for x in _sort_dashboard_products(products,"price")],[2,1,3])
        self.assertEqual([x.nm_id for x in _sort_dashboard_products(products,"price_desc")],[1,2,3])

    def test_reference_attention_is_union_of_real_warning_states(self):
        from types import SimpleNamespace
        from .views import _filter_active_products
        def p(n, **kwargs):
            values=dict(nm_id=n, current_discount=10, effective_discount=25, floor_breached=False, floor_state="met", price_freshness="fresh", quarantine_evidence=None)
            values.update(kwargs)
            return SimpleNamespace(**values)
        products=[p(1),p(2,current_discount=30),p(3,price_freshness="stale"),p(4,quarantine_evidence=True),p(5,floor_state="unknown"),p(6)]
        self.assertEqual([x.nm_id for x in _filter_active_products(products,"attention",set(),{6})],[2,3,4,5,6])
