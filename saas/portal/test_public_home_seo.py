"""SEO and public entry regression tests for NoSale."""
import xml.etree.ElementTree as ET
from unittest.mock import patch

from django.contrib.auth.models import User
from django.http import HttpResponse
from django.test import TestCase, override_settings


@override_settings(
    NOSALE_PUBLIC_BASE_URL="https://nosale.pro",
    NOSALE_YM_COUNTER_ID="",
    NOSALE_YANDEX_VERIFICATION="",
    NOSALE_GOOGLE_VERIFICATION="",
    SAAS_PIN_AUTH_ENABLED=True,
    REQUIRE_EMAIL_VERIFICATION=True,
)
class NoSalePublicSEOTests(TestCase):
    def test_visitor_gets_public_root_not_login_redirect(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ваши скидки под контролем.")
        self.assertContains(response, "Даже когда вы отдыхаете.")
        self.assertContains(response, 'class="welcome-layout"')
        self.assertContains(response, 'id="welcome-auth"')
        self.assertContains(response, 'name="email"')
        self.assertContains(response, 'href="#welcome-headline"')
        self.assertNotContains(response, 'class="public-landing"')
        self.assertNotContains(response, "?next=/")
        self.assertContains(response, 'rel="canonical" href="https://nosale.pro/"')
        self.assertContains(response, "application/ld+json")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertNotIn("X-Robots-Tag", response)

    def test_authenticated_dashboard_remains_unchanged(self):
        user = User.objects.create_user(username="seller@example.test", password="2674")
        self.client.force_login(user)
        with patch("guard.views.dashboard", return_value=HttpResponse("seller area")) as dashboard:
            response = self.client.get("/")
        dashboard.assert_called_once()
        self.assertContains(response, "seller area")
        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow, noarchive")

    def test_private_login_noindex_and_preserves_admin_callback(self):
        response = self.client.get("/login/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow, noarchive")
        self.assertContains(response, 'content="noindex, nofollow, noarchive"')
        response = self.client.get("/login/?next=/admin/")
        self.assertEqual(response.status_code, 200)

    def test_robots_and_sitemap_only_list_public_urls(self):
        robots = self.client.get("/robots.txt")
        self.assertEqual(robots.status_code, 200)
        self.assertIn("text/plain", robots["Content-Type"])
        self.assertIn(b"Disallow: /admin/", robots.content)
        self.assertIn(b"Disallow: /billing/", robots.content)
        self.assertIn(b"Sitemap: https://nosale.pro/sitemap.xml", robots.content)
        sitemap = self.client.get("/sitemap.xml")
        self.assertEqual(sitemap.status_code, 200)
        self.assertIn("application/xml", sitemap["Content-Type"])
        root = ET.fromstring(sitemap.content)
        urls = {node.text for node in root.iter() if node.tag.endswith("loc")}
        self.assertEqual(urls, {
            "https://nosale.pro/",
            "https://nosale.pro/offer/",
            "https://nosale.pro/privacy/",
            "https://nosale.pro/contacts/",
        })

    def test_legal_pages_have_canonical_and_are_indexable(self):
        for path in ("/offer/", "/privacy/", "/contacts/"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, f'<link rel="canonical" href="https://nosale.pro{path}">', html=False)
                self.assertNotIn("X-Robots-Tag", response)

    def test_metrika_only_with_separate_counter_and_explicit_consent(self):
        response = self.client.get("/")
        self.assertNotContains(response, "/static/public-metrika.js")
        with override_settings(NOSALE_YM_COUNTER_ID="123456789"):
            response = self.client.get("/")
            self.assertContains(response, 'data-metrika-id="123456789"')
            self.assertContains(response, 'id="nosale-consent"')
            self.assertNotContains(response, "mc.yandex.ru/metrika/tag.js?id=")

    def test_non_public_pages_never_indexed(self):
        for path in ("/register/", "/password-reset/"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow, noarchive")

    def test_public_home_is_the_original_login_and_accepts_form(self):
        root = self.client.get("/")
        login = self.client.get("/login/")
        for marker in ("welcome-layout", "welcome-auth", "Ваши скидки под контролем."):
            self.assertContains(root, marker)
            self.assertContains(login, marker)
        response = self.client.post("/", {"email": "invalid-address"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "welcome-layout")

    def test_unsafe_method_is_rejected(self):
        response = self.client.put("/", data="data", content_type="text/plain")
        self.assertEqual(response.status_code, 405)


    @override_settings(TOCHKA_BILLING_ENABLED=True,NOSALE_FISCALIZATION_CONFIRMED=True)
    def test_public_standard_uses_approved_offer_and_never_advertises_drafts(self):
        from billing.models import OwnerTariffOffer,StandardTierOffer
        OwnerTariffOffer.objects.create(slug="standard",name="Standard",enabled=True,price_kopeks=59900)
        OwnerTariffOffer.objects.create(slug="smart",name="Smart",enabled=False,price_kopeks=99000)
        for path in ("/","/login/"):
            response=self.client.get(path)
            self.assertContains(response,"599 ₽")
            self.assertContains(response,"С первого включения защиты")
            self.assertNotContains(response,"После подключения магазина")
            self.assertContains(response,"Пример · не реальные данные")
            self.assertNotContains(response,"1290 ₽")
            self.assertNotContains(response,"3990 ₽")
            self.assertNotContains(response,"До 100 товаров")
            self.assertNotContains(response,"Smart")
        StandardTierOffer.objects.filter(tier="s").update(published=True)
        StandardTierOffer.objects.filter(tier="m").update(published=True)
        response=self.client.get("/")
        self.assertContains(response,"Standard S")
        self.assertContains(response,"До 100 товаров · один кабинет")
        self.assertContains(response,"Standard M")
        self.assertContains(response,"До 1000 товаров · один кабинет")
        self.assertNotContains(response,"Standard L")
        offer=self.client.get("/offer/")
        self.assertContains(offer,"Standard M")
        self.assertNotContains(offer,"Standard L")
        OwnerTariffOffer.objects.filter(slug="standard").update(enabled=False)
        response=self.client.get("/")
        self.assertNotContains(response,'id="welcome-offers"')
        self.assertNotContains(response,"599 ₽")

    @override_settings(TOCHKA_BILLING_ENABLED=False,NOSALE_FISCALIZATION_CONFIRMED=False)
    def test_price_disclosure_does_not_claim_acquiring_available(self):
        from billing.models import OwnerTariffOffer
        OwnerTariffOffer.objects.create(slug="standard",name="Standard",enabled=True,price_kopeks=59900)
        response=self.client.get("/")
        self.assertContains(response,"599 ₽")
        self.assertContains(response,"Приём оплаты пока недоступен")

    def test_disabled_capability_not_advertised(self):
        from billing.models import OwnerTariffOffer
        OwnerTariffOffer.objects.create(slug="standard",name="Standard",enabled=True,price_kopeks=59900,features=[])
        response=self.client.get("/")
        self.assertNotContains(response,'id="welcome-offers"')
        self.assertNotContains(response,'id="welcome-product-details"')
