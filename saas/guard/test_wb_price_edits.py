from django.test import SimpleTestCase
from .wb_price_edits import MAX_PRICE, normalize_upload_rows


class OrdinaryPriceUploadContractTests(SimpleTestCase):
    def test_only_explicit_fields_are_sent(self):
        rows = [{"nmID": 1, "price": 1490},
                {"nmID": 2, "discount": 0},
                {"nmID": 3, "price": 2500, "discount": 25}]
        normalized = normalize_upload_rows(rows)
        self.assertEqual(normalized, rows)
        self.assertIsNot(normalized[0], rows[0])

    def test_invalid_or_duplicate_changes_are_rejected(self):
        invalid = [[], [{"nmID": 1}], [{"nmID": True, "price": 100}],
                   [{"nmID": 1, "price": 0}], [{"nmID": 1, "price": -1}],
                   [{"nmID": 1, "price": 10.5}], [{"nmID": 1, "price": True}],
                   [{"nmID": 1, "price": MAX_PRICE + 1}],
                   [{"nmID": 1, "discount": True}], [{"nmID": 1, "discount": 100}],
                   [{"nmID": 1, "price": 100, "sizeID": 9}],
                   [{"nmID": 1, "price": 100}, {"nmID": 1, "discount": 5}],
                   [{"nmID": n, "price": 100} for n in range(1, 1002)]]
        for rows in invalid:
            with self.subTest(rows=rows[:2]):
                with self.assertRaises(ValueError):
                    normalize_upload_rows(rows)
