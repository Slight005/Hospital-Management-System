import unittest
from datetime import date
from pathlib import Path

from flask import Flask, g, request
from app.barcode_scanning import (
    barcode_candidates,
    batch_duplicate,
    match_medicine,
    parse_gs1,
)
from app.pharmacy import bp as pharmacy_bp


class Gs1ParserTests(unittest.TestCase):
    def test_parenthesized_gs1_fields(self):
        parsed = parse_gs1("(01)09506000134352(10)LOT-7(17)271231(21)SERIAL")
        self.assertEqual(parsed["gtin"], "09506000134352")
        self.assertEqual(parsed["batch"], "LOT-7")
        self.assertEqual(parsed["expiry"], date(2027, 12, 31))
        self.assertEqual(parsed["serial"], "SERIAL")
        self.assertTrue(parsed["batch_confident"])

    def test_gs1_fields_with_ascii_group_separator(self):
        parsed = parse_gs1("]d2010950600013435210LOT-7\x1d17271231")
        self.assertEqual(parsed["gtin"], "09506000134352")
        self.assertEqual(parsed["batch"], "LOT-7")
        self.assertEqual(parsed["expiry"], date(2027, 12, 31))

    def test_separatorless_gs1_uses_valid_fixed_width_expiry(self):
        parsed = parse_gs1("010950600013435210LOT717271231")
        self.assertEqual(parsed["batch"], "LOT7")
        self.assertEqual(parsed["expiry"], date(2027, 12, 31))

    def test_expiry_day_zero_means_last_day_of_month(self):
        parsed = parse_gs1("(01)09506000134352(17)270200")
        self.assertEqual(parsed["expiry"], date(2027, 2, 28))

    def test_ambiguous_separatorless_batch_is_not_guessed(self):
        parsed = parse_gs1("010950600013435210LOT1727XX")
        self.assertIsNone(parsed["batch"])
        self.assertFalse(parsed["batch_confident"])

    def test_barcode_matches_gtin_with_or_without_leading_zero(self):
        medicine = {"id": 3, "barcode_sku": "9506000134352"}
        self.assertEqual(barcode_candidates("09506000134352"),
                         ("09506000134352", "9506000134352"))
        self.assertIs(match_medicine([medicine], "09506000134352"), medicine)
        self.assertIs(match_medicine(
            [{"id": 4, "barcode_sku": "09506000134352"}], "09506000134352"
        )["id"], 4)


class BarcodeMatchingRuleTests(unittest.TestCase):
    def test_exact_barcode_match_precedes_other_medicine(self):
        medicines = [
            {"id": 1, "barcode_sku": "SKU-1"},
            {"id": 2, "barcode_sku": "abc-123"},
        ]
        self.assertEqual(match_medicine(medicines, "ABC-123")["id"], 2)

    def test_batch_duplicate_is_case_insensitive_and_medicine_scoped(self):
        existing = [{"medicine_id": 7, "batch_no": "Lot-A"}]
        self.assertTrue(batch_duplicate(7, "lot-a", existing))
        self.assertFalse(batch_duplicate(8, "lot-a", existing))
        self.assertFalse(batch_duplicate(7, "Lot-B", existing))


class ScanPermissionTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).parents[1]
        self.app = Flask(
            __name__,
            template_folder=root / "app" / "templates",
            static_folder=root / "app" / "static",
        )
        self.app.secret_key = "test-only"
        self.app.register_blueprint(pharmacy_bp)
        self.app.add_url_rule("/", "dashboard", lambda: "dashboard")
        self.app.add_url_rule("/logout", "auth.logout", lambda: "logout")

        @self.app.before_request
        def set_test_user():
            g.user = {
                "id": 7,
                "full_name": "Test User",
                "username": "test",
                "role": request.headers.get("X-Test-Role", "pharmacist"),
            }

        @self.app.context_processor
        def inject_test_context():
            return {"clinic_name": "Test Clinic", "csrf_token": lambda: "test-token"}

        self.client = self.app.test_client()

    def test_pharmacy_user_can_open_scan_screen(self):
        response = self.client.get("/pharmacy/stock/scan")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Ready to scan", response.data)

    def test_non_pharmacy_user_is_blocked_by_server(self):
        response = self.client.get("/pharmacy/stock/scan", headers={"X-Test-Role": "cashier"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/")


if __name__ == "__main__":
    unittest.main()
