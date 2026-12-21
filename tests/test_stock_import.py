import csv
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
import unittest

from flask import Flask, g, request
from jinja2 import Environment, FileSystemLoader
from openpyxl import load_workbook

from app.pharmacy import bp as pharmacy_bp
from app.stock_import import (
    IMPORT_HEADERS,
    ImportFileError,
    build_template,
    parse_upload,
    save_import_rows,
    summarize_rows,
    validate_rows,
)


FIXTURES = Path(__file__).parent / "fixtures"
TODAY = date(2026, 10, 24)


def source_row(**overrides):
    values = dict(zip(IMPORT_HEADERS, (
        "Paracetamol", "Paracetamol", "Tablet", "500 mg", "tablet", "",
        "PARA-NEW", "31/12/2028", "100", "2.50", "5.00", "", "20", "50", "",
    )))
    values.update(overrides)
    return values


class FakeImportCursor:
    def __init__(self):
        self.medicines = {}
        self.batches = {}
        self.movements = []
        self.import_row_medicines = {}
        self.last_rows = []
        self.next_medicine_id = 1
        self.next_batch_id = 1

    def execute(self, sql, params=()):
        normalized = " ".join(sql.casefold().split())
        self.last_rows = []
        if normalized.startswith("select id, name, strength, form, barcode_sku from medicines"):
            if "barcode_sku = %s" in normalized and len(params) == 1:
                medicine = next(
                    (item for item in self.medicines.values()
                     if item.get("barcode_sku") == params[0]),
                    None,
                )
                self.last_rows = [medicine] if medicine else []
            else:
                name, strength, form = params[-3:]
                self.last_rows = [
                    item for item in self.medicines.values()
                    if item["name"] == name and item["strength"] == strength and item["form"] == form
                ]
        elif normalized.startswith("select id, medicine_id, batch_no from medicine_batches"):
            for index in range(0, len(params), 2):
                medicine_id, batch_no = params[index:index + 2]
                match = self.batches.get((medicine_id, batch_no))
                if match:
                    self.last_rows.append({
                        "id": match["id"], "medicine_id": medicine_id, "batch_no": batch_no
                    })
        elif normalized.startswith("select id from medicine_batches"):
            for medicine_id, batch_no in zip(params[::2], params[1::2]):
                match = self.batches.get((medicine_id, batch_no))
                if match:
                    self.last_rows.append({"id": match["id"]})
        elif normalized.startswith("select id, selling_price, is_active from medicines"):
            self.last_rows = [
                {"id": medicine_id, "selling_price": self.medicines[medicine_id]["selling_price"],
                 "is_active": 1}
                for medicine_id in params if medicine_id in self.medicines
            ]
        elif normalized.startswith("select id from suppliers"):
            self.last_rows = []

    def executemany(self, sql, rows):
        normalized = " ".join(sql.casefold().split())
        rows = list(rows)
        if normalized.startswith("insert into medicines"):
            for values in rows:
                (name, generic_name, brand, strength, form, unit, barcode_sku,
                 selling_price, minimum, reorder) = values
                medicine_id = self.next_medicine_id
                self.next_medicine_id += 1
                self.medicines[medicine_id] = {
                    "id": medicine_id, "name": name, "generic_name": generic_name,
                    "brand": brand, "strength": strength, "form": form, "unit": unit,
                    "barcode_sku": barcode_sku, "selling_price": Decimal(selling_price),
                    "min_stock_level": minimum, "reorder_level": reorder,
                }
        elif normalized.startswith("insert into medicine_batches"):
            for values in rows:
                medicine_id, batch_no, expiry, price, supplier, received, quantity = values
                batch_id = self.next_batch_id
                self.next_batch_id += 1
                self.batches[(medicine_id, batch_no)] = {
                    "id": batch_id, "medicine_id": medicine_id, "batch_no": batch_no,
                    "expiry": expiry, "price": price, "supplier": supplier,
                    "received": received, "quantity": quantity,
                }
        elif normalized.startswith("update medicine_import_rows"):
            for medicine_id, row_id, import_id in rows:
                self.import_row_medicines[row_id] = (import_id, medicine_id)
        elif normalized.startswith("insert into stock_movements"):
            self.movements.extend(rows)

    def fetchall(self):
        return list(self.last_rows)

    def fetchone(self):
        return self.last_rows[0] if self.last_rows else None


class StockImportTests(unittest.TestCase):
    def _pharmacy_test_app(self):
        template_dir = Path(__file__).parents[1] / "app" / "templates"
        static_dir = Path(__file__).parents[1] / "app" / "static"
        app = Flask(__name__, template_folder=template_dir, static_folder=static_dir)
        app.secret_key = "test-only"
        app.register_blueprint(pharmacy_bp)
        app.add_url_rule("/", "dashboard", lambda: "dashboard")
        app.add_url_rule("/logout", "auth.logout", lambda: "logout")

        @app.before_request
        def set_test_user():
            g.user = {
                "id": 7,
                "full_name": "Pharmacy User",
                "username": "pharmacist",
                "role": (request.headers.get("X-Test-Role") or "pharmacist"),
            }

        @app.context_processor
        def inject_test_context():
            return {
                "clinic_name": "SLIGHT MEDICAL CENTRE",
                "csrf_token": lambda: "test-token",
                "nav_items": [],
            }

        return app

    def test_good_sample_parses_and_groups_same_new_medicine(self):
        parsed = parse_upload(
            (FIXTURES / "stock_import_good.csv").read_bytes(), "stock_import_good.csv"
        )
        self.assertEqual(len(parsed), 2)
        rows = validate_rows(parsed, [], [], [], "pharmacist", TODAY)
        summary = summarize_rows(rows)
        self.assertEqual(summary["valid_rows"], 2)
        self.assertEqual(summary["new_medicines"], 1)
        self.assertEqual(summary["error_rows"], 0)

    def test_error_sample_reports_field_problems(self):
        parsed = parse_upload(
            (FIXTURES / "stock_import_errors.csv").read_bytes(), "stock_import_errors.csv"
        )
        rows = validate_rows(parsed, [], [], [], "pharmacist", TODAY)
        self.assertEqual(sum(row["status"] == "error" for row in rows), 2)
        self.assertTrue(any("in the past" in message for message in rows[0]["messages"]))
        self.assertTrue(any("positive whole number" in message for message in rows[0]["messages"]))
        self.assertTrue(any("Selling price is required" in message for message in rows[1]["messages"]))

    def test_duplicate_sample_marks_both_non_adjacent_source_rows(self):
        parsed = parse_upload(
            (FIXTURES / "stock_import_duplicates.csv").read_bytes(),
            "stock_import_duplicates.csv",
        )
        self.assertEqual([row["row_number"] for row in parsed], [2, 4])
        rows = validate_rows(parsed, [], [], [], "pharmacist", TODAY)
        self.assertEqual([row["status"] for row in rows], ["error", "error"])
        self.assertTrue(all("Duplicate medicine" in " ".join(row["messages"]) for row in rows))

    def test_barcode_matching_takes_priority_over_name_identity(self):
        existing = [{
            "id": 17,
            "name": "Different name",
            "strength": "500 mg",
            "form": "tablet",
            "barcode_sku": "SKU-001",
            "selling_price": Decimal("5.00"),
            "is_active": 1,
        }]
        rows = validate_rows(
            [{"row_number": 2, "source_data": source_row(
                **{"Medicine name": "Paracetamol", "Barcode/SKU": " sku-001 "}
            )}],
            existing, [], [], "pharmacist", TODAY,
        )
        self.assertEqual(rows[0]["medicine_id"], 17)
        self.assertEqual(rows[0]["medicine_action"], "update")
        self.assertEqual(rows[0]["medicine_key"], "existing:17")

    def test_name_strength_form_match_is_trimmed_and_case_insensitive(self):
        existing = [{
            "id": 8,
            "name": "Amoxicillin",
            "strength": "250 MG",
            "form": "Capsule",
            "barcode_sku": None,
            "selling_price": Decimal("2.00"),
            "is_active": 1,
        }]
        rows = validate_rows(
            [{"row_number": 2, "source_data": source_row(
                **{"Medicine name": "  amoxicillin ", "Strength": "250 mg",
                   "Category/form": " capsule "}
            )}],
            existing, [], [], "pharmacist", TODAY,
        )
        self.assertEqual(rows[0]["medicine_id"], 8)
        self.assertEqual(rows[0]["medicine_action"], "update")

    def test_duplicate_existing_batch_is_rejected(self):
        existing = [{
            "id": 8,
            "name": "Paracetamol",
            "strength": "500 mg",
            "form": "Tablet",
            "barcode_sku": None,
            "selling_price": Decimal("5.00"),
            "is_active": 1,
        }]
        rows = validate_rows(
            [{"row_number": 2, "source_data": source_row()}],
            existing, [{"medicine_id": 8, "batch_no": "para-new"}], [],
            "pharmacist", TODAY,
        )
        self.assertEqual(rows[0]["status"], "error")
        self.assertTrue(any("already exists" in message for message in rows[0]["messages"]))

    def test_pharmacist_cannot_bypass_existing_price_change_policy(self):
        existing = [{
            "id": 8, "name": "Paracetamol", "strength": "500 mg", "form": "Tablet",
            "barcode_sku": None, "selling_price": Decimal("5.00"), "is_active": 1,
        }]
        rows = validate_rows(
            [{"row_number": 2, "source_data": source_row(**{"Selling price": "3.00"})}],
            existing, [], [], "pharmacist", TODAY,
        )
        self.assertEqual(rows[0]["status"], "error")
        self.assertTrue(any("requires an admin" in message for message in rows[0]["messages"]))

    def test_confirmed_rows_create_batch_and_bulk_stock_movements(self):
        parsed = [
            {"row_number": 2, "source_data": source_row()},
            {"row_number": 3, "source_data": source_row(
                **{"Batch number": "BAD-EXPIRY", "Expiry date": "01/01/2020"}
            )},
        ]
        rows = validate_rows(parsed, [], [], [], "admin", TODAY)
        for row_id, row in enumerate(rows, start=11):
            row["id"] = row_id
        cursor = FakeImportCursor()
        counts = save_import_rows(
            cursor, 42, "stock.csv", 7, "admin", rows
        )
        self.assertEqual(counts, {
            "created_count": 1, "updated_count": 0, "skipped_count": 1, "failed_count": 0
        })
        self.assertEqual(len(cursor.medicines), 1)
        self.assertEqual(len(cursor.batches), 1)
        self.assertEqual(len(cursor.movements), 1)
        self.assertEqual(cursor.movements[0][2], 100)
        self.assertEqual(cursor.movements[0][5], "stock.csv")
        self.assertEqual(cursor.import_row_medicines[11], (42, 1))

    def test_price_separator_and_expiry_warning(self):
        rows = validate_rows(
            [{"row_number": 2, "source_data": source_row(
                **{"Buying price": "KES 1,200.00", "Selling price": "1,000.00",
                   "Expiry date": "01/03/2027"}
            )}],
            [], [], [], "admin", TODAY,
        )
        self.assertEqual(rows[0]["status"], "warning")
        self.assertEqual(rows[0]["normalized_data"]["purchase_price"], "1200.00")
        self.assertTrue(any("Expiry date is within six months." in message for message in rows[0]["messages"]))
        self.assertTrue(any("Selling price is below the buying price." in message for message in rows[0]["messages"]))

    def test_malformed_thousands_separator_is_rejected(self):
        rows = validate_rows(
            [{"row_number": 2, "source_data": source_row(
                **{"Selling price": "1,2", "Quantity received": "1,2"}
            )}],
            [], [], [], "admin", TODAY,
        )
        self.assertEqual(rows[0]["status"], "error")
        self.assertTrue(any("Selling price is required" in message for message in rows[0]["messages"]))
        self.assertTrue(any("positive whole number" in message for message in rows[0]["messages"]))

    def test_conflicting_barcodes_for_same_new_product_are_rejected(self):
        parsed = [
            {"row_number": 2, "source_data": source_row(**{"Barcode/SKU": "SKU-A"})},
            {"row_number": 3, "source_data": source_row(
                **{"Barcode/SKU": "SKU-B", "Batch number": "PARA-OTHER"}
            )},
        ]
        rows = validate_rows(parsed, [], [], [], "admin", TODAY)
        self.assertTrue(any("Conflicting barcodes/SKUs" in message for message in rows[1]["messages"]))

    def test_xlsx_template_contains_example_and_hidden_notes(self):
        content = build_template("xlsx")
        workbook = load_workbook(BytesIO(content), data_only=True)
        try:
            self.assertEqual(workbook.sheetnames, ["Import", "Notes"])
            self.assertEqual(workbook["Notes"].sheet_state, "hidden")
            self.assertEqual(tuple(cell.value for cell in workbook["Import"][1]), IMPORT_HEADERS)
            self.assertEqual(workbook["Import"]["A2"].value, "Example medicine - replace or delete this row")
        finally:
            workbook.close()
        with self.assertRaisesRegex(ImportFileError, "no medicine rows"):
            parse_upload(content, "template.xlsx")

    def test_xlsx_date_cells_parse_as_dates(self):
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.append(IMPORT_HEADERS)
        sheet.append(("Test medicine", "", "Tablet", "", "unit", "", "B-22",
                      date(2028, 12, 31), 10, 1, 2, "", "", "", ""))
        output = BytesIO()
        workbook.save(output)
        workbook.close()
        parsed = parse_upload(output.getvalue(), "dates.xlsx")
        rows = validate_rows(parsed, [], [], [], "admin", TODAY)
        self.assertEqual(rows[0]["normalized_data"]["expiry_date"], "2028-12-31")

    def test_excel_serial_dates_parse_without_date_cell_formatting(self):
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.append(IMPORT_HEADERS)
        sheet.append(("Test medicine", "", "Tablet", "", "unit", "", "B-23",
                      47017, 10, 1, 2, "", "", "", ""))
        output = BytesIO()
        workbook.save(output)
        workbook.close()
        parsed = parse_upload(output.getvalue(), "serial-dates.xlsx")
        self.assertEqual(parsed[0]["source_data"]["Expiry date"], "2028-09-21")

    def test_csv_template_has_headers_and_example(self):
        content = build_template("csv").decode("utf-8-sig")
        rows = list(csv.reader(StringIO(content)))
        self.assertEqual(tuple(rows[0]), IMPORT_HEADERS)
        self.assertTrue(rows[1][0].startswith("Example medicine"))
        self.assertTrue(any(row and row[0].startswith("# Medicine name:") for row in rows[2:]))

    def test_csv_comment_notes_are_ignored_when_uploading(self):
        content = (
            ",".join(IMPORT_HEADERS) + "\n"
            + ",".join(str(value) for value in (
                "Test medicine", "", "Tablet", "", "unit", "", "B-55",
                "31/12/2028", 10, "1.00", "2.00", "", "", "", "",
            )) + "\n"
            + "# Medicine name: ignored notes\n"
        )
        parsed = parse_upload(content.encode("utf-8"), "stock.csv")
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["source_data"]["Medicine name"], "Test medicine")

    def test_rejects_unsupported_extension_and_missing_headers(self):
        with self.assertRaises(ImportFileError):
            parse_upload(b"invalid", "stock.xls")
        with self.assertRaises(ImportFileError):
            parse_upload(b"Medicine name,Batch number\nTest,B1\n", "stock.csv")

    def test_import_templates_render_without_flask_database(self):
        template_dir = Path(__file__).parents[1] / "app" / "templates"
        env = Environment(loader=FileSystemLoader(template_dir))
        env.globals.update({
            "clinic_name": "SLIGHT MEDICAL CENTRE",
            "csrf_token": lambda: "preview-token",
            "get_flashed_messages": lambda **kwargs: [],
            "g": SimpleNamespace(user=SimpleNamespace(full_name="Pharmacy User", role="pharmacist")),
            "request": SimpleNamespace(path="/pharmacy/imports/new"),
            "url_for": lambda endpoint, **kwargs: "/" + endpoint,
            "nav_items": [],
        })
        for name in ("import_new.html", "import_history.html", "import_preview.html", "import_result.html"):
            env.get_template("pharmacy/" + name)
        new_page = env.get_template("pharmacy/import_new.html").render(tab="import", errors=[])
        self.assertIn("Upload and preview", new_page)
        preview_page = env.get_template("pharmacy/import_preview.html").render(
            tab="import",
            record={"id": 9, "source_filename": "stock.csv", "total_rows": 1,
                    "valid_rows": 1, "error_rows": 0, "new_medicines": 1,
                    "existing_medicines": 0},
            rows=[{"row_number": 2, "status": "ok", "source_data": source_row(),
                   "messages": []}],
            status_filter="", page=1, pages=1, total=1,
        )
        self.assertIn("Import valid rows only (1)", preview_page)

    def test_pharmacy_role_can_access_import_and_cashier_cannot(self):
        client = self._pharmacy_test_app().test_client()
        allowed = client.get("/pharmacy/imports/new", headers={"X-Test-Role": "pharmacist"})
        self.assertEqual(allowed.status_code, 200)
        self.assertIn(b"Download Excel template", allowed.data)
        denied = client.get("/pharmacy/imports/new", headers={"X-Test-Role": "cashier"})
        self.assertEqual(denied.status_code, 302)
        self.assertEqual(denied.headers["Location"], "/")

    def test_template_download_route_serves_xlsx_for_pharmacy(self):
        response = self._pharmacy_test_app().test_client().get(
            "/pharmacy/imports/template/xlsx",
            headers={"X-Test-Role": "pharmacist"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["Content-Type"].startswith(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ))
        self.assertIn("attachment", response.headers["Content-Disposition"])
        workbook = load_workbook(BytesIO(response.data), read_only=True)
        self.assertEqual(workbook.sheetnames, ["Import", "Notes"])
        workbook.close()

    def test_ten_thousand_rows_are_processed_and_row_limit_is_enforced(self):
        output = StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(IMPORT_HEADERS)
        for index in range(10_000):
            writer.writerow(source_row(**{"Batch number": f"BATCH-{index}"}).values())
        content = output.getvalue().encode("utf-8")
        parsed = parse_upload(content, "ten-thousand.csv")
        self.assertEqual(len(parsed), 10_000)
        self.assertEqual(parsed[-1]["row_number"], 10_001)
        rows = validate_rows(parsed, [], [], [], "admin", TODAY)
        self.assertEqual(summarize_rows(rows)["valid_rows"], 10_000)

        writer.writerow(source_row(**{"Batch number": "BATCH-TOO-MANY"}).values())
        with self.assertRaisesRegex(ImportFileError, "at most 10,000"):
            parse_upload(output.getvalue().encode("utf-8"), "too-many.csv")


if __name__ == "__main__":
    unittest.main()
