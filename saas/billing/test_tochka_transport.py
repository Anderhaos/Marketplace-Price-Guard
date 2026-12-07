"""Bank-facing request/response contract checks, without contacting acquiring."""
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from .tochka import AcquiringUnavailable, create_tochka_link


class FakeResponse:
    status = 200

    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, limit):
        return self.body[:limit]


class FakeOpener:
    def __init__(self, response):
        self.response = response
        self.request = None
        self.timeout = None

    def open(self, request, timeout):
        self.request, self.timeout = request, timeout
        return self.response


@override_settings(
    TOCHKA_BILLING_ENABLED=True,
    TOCHKA_JWT_TOKEN="test-token-not-a-bank-secret",
    TOCHKA_CUSTOMER_CODE="300000092",
    TOCHKA_MERCHANT_ID="200000000001056",
    TOCHKA_API_BASE="https://enter.tochka.com/uapi",
    NOSALE_PAYMENT_RETURN_BASE="https://nosale.svdev.pro",
    NOSALE_FISCALIZATION_CONFIRMED=True,
    NOSALE_TOCHKA_TAX_SYSTEM_CODE="usn_income",
    NOSALE_TOCHKA_VAT_TYPE="none",
    NOSALE_TOCHKA_RECEIPT_PAYMENT_METHOD="full_payment",
)
class TochkaTransportContractTests(SimpleTestCase):
    def setUp(self):
        self.payment = SimpleNamespace(pk=42, amount_kopeks=99000, plan="standard", period_months=1, user=SimpleNamespace(email="buyer@example.test"))

    def test_creates_real_documented_payment_link_request_and_parses_bank_data(self):
        opener = FakeOpener(FakeResponse({"Data": {
            "paymentLink": "https://merch.tochka.com/order/?uuid=test",
            "operationId": "example-bank-operation-id",
        }}))
        with patch("billing.tochka.build_opener", return_value=opener):
            payment_url, operation_id = create_tochka_link(self.payment)
        self.assertEqual(payment_url, "https://merch.tochka.com/order/?uuid=test")
        self.assertEqual(operation_id, "example-bank-operation-id")
        self.assertEqual(opener.request.full_url, "https://enter.tochka.com/uapi/acquiring/v1.0/payments_with_receipt")
        self.assertEqual(opener.request.get_method(), "POST")
        self.assertEqual(opener.request.get_header("Authorization"), "Bearer test-token-not-a-bank-secret")
        self.assertEqual(opener.timeout, 12)
        body = json.loads(opener.request.data)
        self.assertEqual(list(body), ["Data"])
        data = body["Data"]
        self.assertEqual(data["amount"], 990.00)  # RUB, never kopeks
        self.assertEqual(data["customerCode"], "300000092")
        self.assertEqual(data["merchantId"], "200000000001056")
        self.assertEqual(data["paymentLinkId"], "nosale-42")
        self.assertEqual(data["taxSystemCode"], "usn_income")
        self.assertEqual(data["Client"], {"email": "buyer@example.test"})
        self.assertEqual(data["saveCard"], False)
        self.assertEqual(data["preAuthorization"], False)
        self.assertEqual(data["Items"], [{
            "name": "NoSale Standard — доступ на 1 мес.",
            "amount": 990.0, "quantity": 1, "vatType": "none",
            "paymentMethod": "full_payment", "paymentObject": "service",
            "measure": "шт.",
        }])
        self.assertEqual(data["Items"][0]["amount"], data["amount"])
        self.assertEqual(data["paymentMode"], ["card", "sbp"])
        self.assertEqual(data["ttl"], 30)
        # Bank-standard success/failure pages: neither payment method must
        # force the browser back to NoSale after payment or failure.
        self.assertNotIn("redirectUrl", data)
        self.assertNotIn("failRedirectUrl", data)
        self.assertNotIn("webhookUrl", data)  # Register event via Tochka ManageWebhookData API

    def test_tier_name_and_amount_in_fiscal_receipt(self):
        self.payment.standard_tier = "m"
        self.payment.amount_kopeks = 129000
        opener = FakeOpener(FakeResponse({"Data": {
            "paymentLink": "https://merch.tochka.com/order/test",
            "operationId": "fixture",
        }}))
        with patch("billing.tochka.build_opener", return_value=opener):
            create_tochka_link(self.payment)
        data = json.loads(opener.request.data)["Data"]
        self.assertEqual(data["amount"], 1290.0)
        self.assertEqual(data["Items"][0]["amount"], 1290.0)
        self.assertEqual(data["Items"][0]["name"], "NoSale Standard M — доступ на 1 мес.")

    def test_accepts_verified_live_tochka_securepaytb_payment_host(self):
        opener = FakeOpener(FakeResponse({"Data": {
            "paymentLink": "https://merch.securepaytb.ru/order/?uuid=bank-test",
            "operationId": "bank-operation",
            "merchantId": "200000000001056",
            "paymentLinkId": "nosale-42",
        }}))
        with patch("billing.tochka.build_opener", return_value=opener):
            url, operation = create_tochka_link(self.payment)
        self.assertEqual(url, "https://merch.securepaytb.ru/order/?uuid=bank-test")
        self.assertEqual(operation, "bank-operation")

    def test_rejects_securepaytb_lookalike_hosts(self):
        from .tochka import validate_payment_url

        for malicious_url in (
            "https://merch.securepaytb.ru.attacker.invalid/order/test",
            "https://securepaytb.ru.attacker.invalid/order/test",
            "http://merch.securepaytb.ru/order/test",
            "https://evil@merch.securepaytb.ru/order/test",
            "https://merch.securepaytb.ru:443/order/test",
            "https://fake.securepaytb.ru/order/test",
        ):
            with self.subTest(url=malicious_url):
                with self.assertRaises(AcquiringUnavailable):
                    validate_payment_url(malicious_url)

    def test_refuses_bank_response_without_operation_id(self):
        opener = FakeOpener(FakeResponse({"Data": {"paymentLink": "https://merch.tochka.com/order/test"}}))
        with patch("billing.tochka.build_opener", return_value=opener):
            with self.assertRaises(AcquiringUnavailable):
                create_tochka_link(self.payment)

    def test_refuses_bank_response_redirecting_to_foreign_domain(self):
        opener = FakeOpener(FakeResponse({"Data": {
            "paymentLink": "https://merch.tochka.com.attacker.invalid/pay",
            "operationId": "example-operation",
        }}))
        with patch("billing.tochka.build_opener", return_value=opener):
            with self.assertRaises(AcquiringUnavailable):
                create_tochka_link(self.payment)

    def test_fiscalization_must_be_confirmed_before_bank_api(self):
        with override_settings(NOSALE_FISCALIZATION_CONFIRMED=False):
            with patch("billing.tochka.build_opener") as bank:
                with self.assertRaises(AcquiringUnavailable):
                    create_tochka_link(self.payment)
                bank.assert_not_called()

    def test_buyer_email_mandatory_for_receipt(self):
        self.payment.user.email = ""
        with patch("billing.tochka.build_opener") as bank:
            with self.assertRaises(AcquiringUnavailable):
                create_tochka_link(self.payment)
            bank.assert_not_called()

    def test_tax_and_vat_must_be_confirmed_and_never_guessed(self):
        for values in ({"NOSALE_TOCHKA_TAX_SYSTEM_CODE": ""},
                       {"NOSALE_TOCHKA_VAT_TYPE": "guess"},
                       {"NOSALE_TOCHKA_RECEIPT_PAYMENT_METHOD": ""}):
            with self.subTest(values=values), override_settings(**values):
                with patch("billing.tochka.build_opener") as bank:
                    with self.assertRaises(AcquiringUnavailable):
                        create_tochka_link(self.payment)
                    bank.assert_not_called()

    def test_bank_response_wrong_merchant_or_order_ref_rejected(self):
        for values in ({"merchantId": "foreign"}, {"paymentLinkId": "beclients-42"}):
            with self.subTest(values=values):
                response = {"Data": {
                    "paymentLink": "https://merch.tochka.com/order/?uuid=test",
                    "operationId": "fixture", **values,
                }}
                with patch("billing.tochka.build_opener", return_value=FakeOpener(FakeResponse(response))):
                    with self.assertRaises(AcquiringUnavailable):
                        create_tochka_link(self.payment)
