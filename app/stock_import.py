import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
import hashlib
import json
import re
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.utils.datetime import from_excel


MAX_IMPORT_BYTES = 16 * 1024 * 1024
MAX_IMPORT_ROWS = 10_000
MAX_IMPORT_PHYSICAL_ROWS = 100_000
MAX_XLSX_UNCOMPRESSED = 128 * 1024 * 1024
MAX_XLSX_MEMBERS = 200
MAX_IMPORT_PRICE = Decimal("9999999.99")
EXPIRY_WARNING_MONTHS = 6
TEMPLATE_MEDICINE_NAME = "Example medicine - replace or delete this row"
TEMPLATE_ROW_MARKER = "DELETE-EXAMPLE-ROW"

IMPORT_HEADERS = (
    "Medicine name",
    "Generic name",
    "Category/form",
    "Strength",
    "Unit of measure",
    "Barcode/SKU",
    "Batch number",
    "Expiry date",
    "Quantity received",
    "Buying price",
    "Selling price",
    "Supplier",
    "Minimum stock level",
    "Reorder level",
    "Received date",
)

REQUIRED_HEADERS = (
    "medicine name",
    "batch number",
    "expiry date",
    "quantity received",
    "selling price",
)

TEMPLATE_EXAMPLE = (
    TEMPLATE_MEDICINE_NAME,
    "Paracetamol",
    "Tablet",
    "500 mg",
    "tablet",
    "",
    TEMPLATE_ROW_MARKER,
    "31/12/2027",
    "100",
    "2.50",
    "5.00",
    "",
    "20",
    "50",
    "",
)

TEMPLATE_NOTES = (
    ("Column", "Description"),
    ("Medicine name", "Required. Name used to find or create a medicine."),
    ("Generic name", "Optional generic/active ingredient name."),
    ("Category/form", "Optional form, such as tablet, syrup or injection."),
    ("Strength", "Optional strength, such as 500 mg."),
    ("Unit of measure", "Optional stock unit. Defaults to unit."),
    ("Barcode/SKU", "Optional unique product code; matched before name, strength and form."),
    ("Batch number", "Required. Must be unique for the matched medicine."),
    ("Expiry date", "Required. Use YYYY-MM-DD or DD/MM/YYYY; dates must be in the future."),
    ("Quantity received", "Required positive whole number."),
    ("Buying price", "Optional non-negative unit cost. Blank values are recorded as 0.00 with a warning."),
    ("Selling price", "Required non-negative unit price."),
    ("Supplier", "Optional exact supplier name from the active supplier list."),
    ("Minimum stock level", "Optional non-negative low-stock threshold."),
    ("Reorder level", "Optional non-negative reorder threshold."),
    ("Received date", "Optional date no later than today; blank defaults to today."),
)


class ImportFileError(ValueError):
    """The uploaded file cannot be parsed as a supported import file."""


def normalise_text(value):
    if value is None:
        return ""
    return " ".join(str(value).split())


def normalise_key(value):
    return normalise_text(value).casefold()


def medicine_identity(name, strength, form):
    return "|".join(normalise_key(part) for part in (name, strength, form))


def _cell_text(value):
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return normalise_text(value)


def json_value(value):
    if isinstance(value, (dict, list)):
        return value
    if value is None:
        return None
    return json.loads(value)


def _column_key(value):
    return re.sub(r"[^a-z0-9]+", " ", normalise_text(value).casefold()).strip()


def _row_is_blank(values):
    return not any(normalise_text(value) for value in values)


def _rows_from_csv(content):
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ImportFileError("The CSV file must use UTF-8 encoding.") from exc
    try:
        yield from csv.reader(StringIO(text, newline=""))
    except csv.Error as exc:
        raise ImportFileError("The CSV file could not be read.") from exc


def _rows_from_xlsx(content):
    try:
        with ZipFile(BytesIO(content)) as archive:
            members = archive.infolist()
            if len(members) > MAX_XLSX_MEMBERS:
                raise ImportFileError("The workbook has too many internal files.")
            if sum(item.file_size for item in members) > MAX_XLSX_UNCOMPRESSED:
                raise ImportFileError("The expanded workbook is too large.")
            if any(item.compress_size and item.file_size / item.compress_size > 1000
                   for item in members):
                raise ImportFileError("The workbook compression ratio is not accepted.")
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except ImportFileError:
        raise
    except (BadZipFile, InvalidFileException, OSError, ValueError) as exc:
        raise ImportFileError("The XLSX file is damaged or invalid.") from exc
    try:
        sheet = workbook.active
        if sheet is None:
            workbook.close()
            raise ImportFileError("The workbook has no active worksheet.")
    except Exception:
        workbook.close()
        raise

    def workbook_rows():
        try:
            yield from sheet.iter_rows(values_only=True)
        except Exception as exc:
            raise ImportFileError("The XLSX file is damaged or invalid.") from exc
        finally:
            workbook.close()

    return workbook_rows()


def parse_upload(content, filename):
    if not content:
        raise ImportFileError("Choose a file to upload.")
    if len(content) > MAX_IMPORT_BYTES:
        raise ImportFileError("Files must be 16 MB or smaller.")
    extension = filename.rsplit(".", 1)[-1].casefold() if "." in filename else ""
    if extension == "csv":
        rows = _rows_from_csv(content)
    elif extension == "xlsx":
        rows = _rows_from_xlsx(content)
    else:
        raise ImportFileError("Upload a .csv or .xlsx file.")
    row_iterator = iter(rows)
    try:
        header_row = next(row_iterator)
    except StopIteration:
        raise ImportFileError("The file is empty.")

    header_map = {}
    for index, value in enumerate(header_row):
        key = _column_key(value)
        if key:
            if key in header_map:
                raise ImportFileError(f"The header “{value}” appears more than once.")
            header_map[key] = index
    missing = [label for label in REQUIRED_HEADERS if label not in header_map]
    if missing:
        raise ImportFileError("Missing required columns: " + ", ".join(missing) + ".")

    header_keys = [_column_key(header) for header in IMPORT_HEADERS]
    date_headers = {"expiry date", "received date"}
    parsed = []
    for row_number, values in enumerate(row_iterator, start=2):
        if row_number > MAX_IMPORT_PHYSICAL_ROWS + 1:
            raise ImportFileError("The file contains too many physical rows.")
        if values and normalise_text(values[0]).startswith("#"):
            continue
        if _row_is_blank(values):
            continue
        if len(parsed) >= MAX_IMPORT_ROWS:
            raise ImportFileError(f"The file can contain at most {MAX_IMPORT_ROWS:,} data rows.")
        source = {}
        for header, key in zip(IMPORT_HEADERS, header_keys):
            index = header_map.get(key)
            value = values[index] if index is not None and index < len(values) else ""
            if key in date_headers and isinstance(value, (int, float)) and not isinstance(value, bool):
                excel_date = _to_date(value, excel_dates=True)
                source[header] = excel_date.isoformat() if excel_date else ""
            else:
                source[header] = _cell_text(value)
        if (normalise_key(source["Medicine name"]) == normalise_key(TEMPLATE_MEDICINE_NAME)
                and normalise_key(source["Batch number"]) == normalise_key(TEMPLATE_ROW_MARKER)):
            continue
        parsed.append({"row_number": row_number, "source_data": source})
    if not parsed:
        raise ImportFileError("The file contains a header but no medicine rows.")
    return parsed


def _to_date(value, excel_dates=False):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = normalise_text(value)
    if not raw:
        return None
    if excel_dates and isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            converted = from_excel(value)
            if isinstance(converted, datetime):
                return converted.date()
            return converted if isinstance(converted, date) else None
        except (OverflowError, TypeError, ValueError):
            return None
    if excel_dates and re.fullmatch(r"\d+(?:\.\d+)?", raw):
        try:
            converted = from_excel(float(raw))
            if isinstance(converted, datetime):
                return converted.date()
            return converted if isinstance(converted, date) else None
        except (OverflowError, TypeError, ValueError):
            return None
    for date_format in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(raw, date_format).date()
        except ValueError:
            pass
    return None


def _to_money(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        raw = value
    elif isinstance(value, (int, float)):
        raw = Decimal(str(value))
    else:
        text = normalise_text(value)
        text = re.sub(r"^(?:KES|KSH)\s*", "", text, flags=re.IGNORECASE)
        text = text.replace(" ", "")
        if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?", text):
            return None
        try:
            raw = Decimal(text.replace(",", ""))
        except InvalidOperation:
            return None
    if not raw.is_finite() or raw < 0 or raw > MAX_IMPORT_PRICE:
        return None
    try:
        return raw.quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def _to_quantity(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (str, bytes)):
        text = normalise_text(value)
        if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.0+)?", text):
            return None
        value = text.replace(",", "")
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if (not number.is_finite() or number != number.to_integral_value()
            or number < 1 or number > 100_000):
        return None
    result = int(number)
    return result


def _to_level(value):
    if value is None or not normalise_text(value):
        return None
    if isinstance(value, (str, bytes)):
        text = normalise_text(value)
        if not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.0+)?", text):
            return False
        value = text.replace(",", "")
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return False
    if (not number.is_finite() or number != number.to_integral_value()
            or number < 0 or number > 2_147_483_647):
        return False
    result = int(number)
    return result


def _months_after(day, months):
    month = day.month - 1 + months
    year = day.year + month // 12
    month = month % 12 + 1
    next_month = date(year + (month == 12), (month % 12) + 1, 1)
    last_day = (next_month - timedelta(days=1)).day
    return date(year, month, min(day.day, last_day))


def validate_rows(rows, medicines, existing_batches, suppliers, role, today=None):
    today = today or date.today()
    by_barcode = {}
    by_identity = {}
    for medicine in medicines:
        barcode = normalise_key(medicine.get("barcode_sku"))
        if barcode:
            by_barcode.setdefault(barcode, medicine)
        identity = medicine_identity(medicine["name"], medicine.get("strength"), medicine.get("form"))
        by_identity.setdefault(identity, medicine)

    suppliers_by_name = {normalise_key(item["name"]): item["id"] for item in suppliers}
    existing_batch_keys = set()
    for batch in existing_batches:
        if isinstance(batch, dict):
            medicine_id, batch_no = batch["medicine_id"], batch["batch_no"]
        else:
            medicine_id, batch_no = batch
        existing_batch_keys.add((int(medicine_id), normalise_key(batch_no)))
    planned_by_barcode = {}
    planned_by_identity = {}
    planned_identity_by_key = {}
    planned_barcode_by_identity = {}
    planned_selling_prices = {}
    used_batch_keys = {}
    results = []
    result_index_by_row = {}

    for row in rows:
        row_number = row["row_number"]
        source = row["source_data"]
        errors, warnings = [], []
        data = {}

        name = normalise_text(source.get("Medicine name"))
        if not name:
            errors.append("Medicine name is required.")
        elif len(name) > 150:
            errors.append("Medicine name must be 150 characters or fewer.")
        data["name"] = name

        generic_name = normalise_text(source.get("Generic name"))
        form = normalise_text(source.get("Category/form"))
        strength = normalise_text(source.get("Strength"))
        unit = normalise_text(source.get("Unit of measure")) or "unit"
        barcode = normalise_text(source.get("Barcode/SKU")) or None
        batch_no = normalise_text(source.get("Batch number"))
        expiry = _to_date(source.get("Expiry date"), excel_dates=True)
        quantity = _to_quantity(source.get("Quantity received"))
        raw_buying_price = source.get("Buying price")
        if normalise_text(raw_buying_price):
            buying_price = _to_money(raw_buying_price)
            if buying_price is None:
                errors.append("Buying price must be a non-negative amount.")
        else:
            buying_price = Decimal("0.00")
            warnings.append("Buying price is blank; 0.00 will be recorded.")
        selling_price = _to_money(source.get("Selling price"))
        if selling_price is None:
            errors.append("Selling price is required and must be a non-negative amount.")
        elif buying_price is not None and selling_price < buying_price:
            warnings.append("Selling price is below the buying price.")
        supplier_name = normalise_text(source.get("Supplier"))
        supplier_id = suppliers_by_name.get(normalise_key(supplier_name)) if supplier_name else None
        if supplier_name and supplier_id is None:
            errors.append(f"Supplier “{supplier_name}” does not match an active supplier.")

        if not batch_no:
            errors.append("Batch number is required.")
        elif len(batch_no) > 60:
            errors.append("Batch number must be 60 characters or fewer.")
        if expiry is None:
            errors.append("Expiry date is required and must use YYYY-MM-DD or DD/MM/YYYY.")
        elif expiry <= today:
            errors.append("Expiry date is in the past or expires today.")
        elif expiry <= _months_after(today, EXPIRY_WARNING_MONTHS):
            warnings.append("Expiry date is within six months.")
        if quantity is None:
            errors.append("Quantity received must be a positive whole number no greater than 100,000.")

        for label, value, limit in (
            ("Generic name", generic_name, 150),
            ("Category/form", form, 50),
            ("Strength", strength, 50),
            ("Unit of measure", unit, 30),
            ("Barcode/SKU", barcode or "", 100),
        ):
            if value and len(value) > limit:
                errors.append(f"{label} must be {limit} characters or fewer.")
        if supplier_name and len(supplier_name) > 120:
            errors.append("Supplier must be 120 characters or fewer.")
        if barcode and len(barcode) > 100:
            errors.append("Barcode/SKU must be 100 characters or fewer.")

        minimum = _to_level(source.get("Minimum stock level"))
        reorder = _to_level(source.get("Reorder level"))
        if minimum is False:
            errors.append("Minimum stock level must be a non-negative whole number.")
        if reorder is False:
            errors.append("Reorder level must be a non-negative whole number.")

        received_raw = source.get("Received date")
        received = _to_date(received_raw, excel_dates=True) if normalise_text(received_raw) else today
        if received is None:
            errors.append("Received date must use YYYY-MM-DD or DD/MM/YYYY.")
        elif received > today:
            errors.append("Received date cannot be in the future.")

        medicine = None
        medicine_key = None
        action = None
        if name:
            identity = medicine_identity(name, strength, form)
            barcode_key = normalise_key(barcode)
            barcode_planned_key = planned_by_barcode.get(barcode_key) if barcode_key else None
            identity_planned_key = planned_by_identity.get(identity)
            if barcode_key and barcode_key in by_barcode:
                medicine = by_barcode[barcode_key]
            elif identity in by_identity:
                medicine = by_identity[identity]
            elif barcode_planned_key:
                medicine_key = barcode_planned_key
                if planned_identity_by_key.get(medicine_key) != identity:
                    errors.append("Barcode/SKU is already assigned to another medicine in this file.")
            elif identity_planned_key:
                medicine_key = identity_planned_key
                previous_barcode = planned_barcode_by_identity.get(identity)
                if barcode_key and previous_barcode and barcode_key != previous_barcode:
                    errors.append("Conflicting barcodes/SKUs were supplied for the same medicine.")
            else:
                medicine_key = "new:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()
            if medicine is not None:
                medicine_key = f"existing:{medicine['id']}"
                action = "update"
                if not medicine.get("is_active", 1):
                    errors.append("The matched medicine is inactive; reactivate it before importing stock.")
                if selling_price is not None and role != "admin":
                    current_price = Decimal(medicine["selling_price"])
                    maximum = (current_price * Decimal("1.5")).quantize(Decimal("0.01"))
                    if selling_price < current_price or selling_price > maximum:
                        errors.append(
                            "This selling-price change requires an admin; use the usual price request."
                        )
            else:
                action = "create"
                planned_by_identity.setdefault(identity, medicine_key)
                planned_identity_by_key.setdefault(medicine_key, identity)
                if barcode_key:
                    planned_by_barcode.setdefault(barcode_key, medicine_key)
                    planned_barcode_by_identity.setdefault(identity, barcode_key)

        data.update({
            "generic_name": generic_name or None,
            "form": form or None,
            "strength": strength or None,
            "unit": unit,
            "barcode_sku": barcode,
            "batch_no": batch_no,
            "expiry_date": expiry.isoformat() if expiry else None,
            "quantity": quantity,
            "purchase_price": str(buying_price) if buying_price is not None else None,
            "selling_price": str(selling_price) if selling_price is not None else None,
            "supplier_id": supplier_id,
            "min_stock_level": minimum if minimum is not False else None,
            "reorder_level": reorder if reorder is not False else None,
            "received_date": received.isoformat() if received else None,
        })

        if medicine_key and selling_price is not None and not errors:
            previous_price = planned_selling_prices.get(medicine_key)
            if previous_price is not None and previous_price != selling_price:
                warnings.append(
                    "The last valid row for this medicine sets its catalog selling price."
                )
            planned_selling_prices[medicine_key] = selling_price

        if medicine is not None and batch_no:
            duplicate_key = (int(medicine["id"]), normalise_key(batch_no))
            if duplicate_key in existing_batch_keys:
                errors.append(f"Batch “{batch_no}” already exists for this medicine.")
            if duplicate_key in used_batch_keys:
                previous = used_batch_keys[duplicate_key]
                message = f"Duplicate medicine and batch number in this file (also row {previous})."
                errors.append(message)
                results[result_index_by_row[previous]]["errors"].append(
                    f"Duplicate medicine and batch number in this file (also row {row_number})."
                )
            else:
                used_batch_keys[duplicate_key] = row_number
        elif medicine_key and batch_no:
            duplicate_key = (medicine_key, normalise_key(batch_no))
            if duplicate_key in used_batch_keys:
                previous = used_batch_keys[duplicate_key]
                errors.append(f"Duplicate medicine and batch number in this file (also row {previous}).")
                results[result_index_by_row[previous]]["errors"].append(
                    f"Duplicate medicine and batch number in this file (also row {row_number})."
                )
            else:
                used_batch_keys[duplicate_key] = row_number

        if errors:
            status = "error"
        elif warnings:
            status = "warning"
        else:
            status = "ok"
        results.append({
            "row_number": row_number,
            "source_data": source,
            "normalized_data": data,
            "status": status,
            "medicine_action": action,
            "medicine_key": medicine_key,
            "medicine_id": medicine["id"] if medicine is not None else None,
            "warnings": warnings,
            "errors": errors,
        })
        result_index_by_row[row_number] = len(results) - 1

    for result in results:
        if result["errors"]:
            result["status"] = "error"
        result["messages"] = [
            f"Row {result['row_number']}: {message}"
            for message in result["warnings"] + result["errors"]
        ]
        result.pop("errors", None)
        result.pop("warnings", None)
    return results


def summarize_rows(rows):
    valid = [row for row in rows if row["status"] != "error"]
    return {
        "total_rows": len(rows),
        "valid_rows": len(valid),
        "error_rows": len(rows) - len(valid),
        "new_medicines": len({row["medicine_key"] for row in valid
                              if row["medicine_action"] == "create"}),
        "existing_medicines": len({row["medicine_id"] for row in valid
                                    if row["medicine_action"] == "update"}),
    }


def build_template(file_format):
    if file_format == "csv":
        output = StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(IMPORT_HEADERS)
        writer.writerow(TEMPLATE_EXAMPLE)
        writer.writerow(("# Column notes (comment lines are ignored on upload)",))
        for label, description in TEMPLATE_NOTES[1:]:
            writer.writerow((f"# {label}: {description}",))
        return output.getvalue().encode("utf-8-sig")
    if file_format != "xlsx":
        raise ImportFileError("Choose CSV or XLSX.")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Import"
    sheet.append(IMPORT_HEADERS)
    sheet.append(TEMPLATE_EXAMPLE)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:O2"
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="0F4C4A")
        cell.alignment = Alignment(wrap_text=True)
    for index, header in enumerate(IMPORT_HEADERS, start=1):
        sheet.column_dimensions[chr(64 + index)].width = max(16, min(28, len(header) + 4))
    notes = workbook.create_sheet("Notes")
    notes.append(TEMPLATE_NOTES[0])
    for item in TEMPLATE_NOTES[1:]:
        notes.append(item)
    notes.sheet_state = "hidden"
    notes.column_dimensions["A"].width = 28
    notes.column_dimensions["B"].width = 88
    for cell in notes[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="0F4C4A")
    for row in notes.iter_rows(min_row=2):
        row[1].alignment = Alignment(wrap_text=True, vertical="top")
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def chunks(values, size=500):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _fetch_created_medicine_ids(cursor, new_medicines):
    by_identity = {}
    by_barcode = {}
    unique = {item["medicine_key"]: item for item in new_medicines}
    for group in chunks(list(unique.values()), 100):
        clauses, params = [], []
        for item in group:
            data = item["data"]
            barcode = data["barcode_sku"]
            if barcode:
                clauses.append("barcode_sku = %s")
                params.append(barcode)
            else:
                clauses.append("(name = %s AND strength IS NOT DISTINCT FROM %s "
                               "AND form IS NOT DISTINCT FROM %s)")
                params.extend((data["name"], data["strength"], data["form"]))
        cursor.execute(
            "SELECT id, name, strength, form, barcode_sku FROM medicines WHERE "
            + " OR ".join(clauses),
            params,
        )
        for medicine in cursor.fetchall():
            identity = medicine_identity(
                medicine["name"], medicine.get("strength"), medicine.get("form")
            )
            by_identity.setdefault(identity, medicine["id"])
            if medicine.get("barcode_sku"):
                by_barcode[normalise_key(medicine["barcode_sku"])] = medicine["id"]
    resolved = {}
    for key, item in unique.items():
        data = item["data"]
        medicine_id = (by_barcode.get(normalise_key(data["barcode_sku"]))
                       if data["barcode_sku"] else None)
        if medicine_id is None:
            medicine_id = by_identity.get(medicine_identity(
                data["name"], data["strength"], data["form"]
            ))
        if medicine_id is None:
            raise RuntimeError("A newly inserted medicine could not be found during import.")
        resolved[key] = medicine_id
    return resolved


def _find_existing_medicine_ids(cursor, new_medicines):
    by_identity = {}
    by_barcode = {}
    unique = {item["medicine_key"]: item for item in new_medicines}
    for group in chunks(list(unique.values()), 100):
        clauses, params = [], []
        for item in group:
            data = item["data"]
            if data["barcode_sku"]:
                clauses.append("barcode_sku = %s")
                params.append(data["barcode_sku"])
            clauses.append("(name = %s AND strength IS NOT DISTINCT FROM %s "
                           "AND form IS NOT DISTINCT FROM %s)")
            params.extend((data["name"], data["strength"], data["form"]))
        cursor.execute(
            "SELECT id, name, strength, form, barcode_sku FROM medicines WHERE "
            + " OR ".join(clauses)
            + " ORDER BY id FOR UPDATE",
            params,
        )
        for medicine in cursor.fetchall():
            identity = medicine_identity(
                medicine["name"], medicine.get("strength"), medicine.get("form")
            )
            by_identity.setdefault(identity, medicine["id"])
            if medicine.get("barcode_sku"):
                by_barcode[normalise_key(medicine["barcode_sku"])] = medicine["id"]
    resolved = {}
    for key, item in unique.items():
        data = item["data"]
        medicine_id = (by_barcode.get(normalise_key(data["barcode_sku"]))
                       if data["barcode_sku"] else None)
        if medicine_id is None:
            medicine_id = by_identity.get(medicine_identity(
                data["name"], data["strength"], data["form"]
            ))
        if medicine_id is not None:
            resolved[key] = medicine_id
    return resolved


def save_import_rows(cursor, import_id, source_filename, user_id, role, rows):
    valid_rows = [row for row in rows if row["status"] != "error"]
    new_medicines = {}
    for row in valid_rows:
        data = row["normalized_data"]
        if row["medicine_action"] == "create":
            if row["medicine_key"] not in new_medicines:
                new_medicines[row["medicine_key"]] = {
                    "medicine_key": row["medicine_key"], "data": dict(data)
                }
            else:
                current = new_medicines[row["medicine_key"]]["data"]
                for key in ("generic_name", "strength", "form", "barcode_sku",
                            "min_stock_level", "reorder_level"):
                    if data.get(key) is not None:
                        current[key] = data[key]
                current["name"] = data["name"]
                current["unit"] = data["unit"]
                current["selling_price"] = data["selling_price"]

    # Re-match new products at confirmation time so another import or manual
    # medicine addition since preview cannot create a duplicate product record.
    appeared_since_preview = _find_existing_medicine_ids(cursor, list(new_medicines.values()))
    updates = {}
    medicine_for_row = {}
    medicines_to_create = {
        key: value for key, value in new_medicines.items()
        if key not in appeared_since_preview
    }
    for row in valid_rows:
        data = row["normalized_data"]
        if row["medicine_action"] == "update":
            medicine_id = row["medicine_id"]
            updates[medicine_id] = data
            medicine_for_row[row["id"]] = medicine_id
        elif row["medicine_key"] in appeared_since_preview:
            medicine_id = appeared_since_preview[row["medicine_key"]]
            updates[medicine_id] = data
            medicine_for_row[row["id"]] = medicine_id

    new_values = []
    for entry in medicines_to_create.values():
        data = entry["data"]
        new_values.append((
            data["name"], data["generic_name"], None, data["strength"], data["form"],
            data["unit"], data["barcode_sku"], data["selling_price"],
            data["min_stock_level"] or 0, data["reorder_level"] or 0,
        ))
    for group in chunks(new_values):
        cursor.executemany(
            "INSERT INTO medicines (name, generic_name, brand, strength, form, unit, barcode_sku, "
            "selling_price, min_stock_level, reorder_level) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            group,
        )
    new_ids = (
        _fetch_created_medicine_ids(cursor, list(medicines_to_create.values()))
        if medicines_to_create else {}
    )
    for row in valid_rows:
        if row["medicine_action"] == "create" and row["medicine_key"] not in appeared_since_preview:
            medicine_for_row[row["id"]] = new_ids[row["medicine_key"]]

    row_medicine_values = [
        (medicine_for_row[row["id"]], row["id"])
        for row in valid_rows
    ]
    for group in chunks(row_medicine_values):
        cursor.executemany(
            "UPDATE medicine_import_rows SET medicine_id=%s WHERE id=%s AND import_id=%s",
            [(medicine_id, row_id, import_id) for medicine_id, row_id in group],
        )

    update_values = []
    for medicine_id, data in updates.items():
        update_values.append((
            data["name"], data["generic_name"], data["strength"], data["form"], data["unit"],
            data["barcode_sku"], data["selling_price"],
            data["min_stock_level"], data["reorder_level"], medicine_id,
        ))
    current_medicines = {}
    for group in chunks(list(updates), 500):
        placeholders = ",".join("%s" for _ in group)
        cursor.execute(
            "SELECT id, selling_price, is_active FROM medicines "
            f"WHERE id IN ({placeholders}) FOR UPDATE",
            group,
        )
        current_medicines.update({row["id"]: row for row in cursor.fetchall()})
    for medicine_id, data in updates.items():
        current = current_medicines.get(medicine_id)
        if current is None:
            raise RuntimeError("A matched medicine disappeared before the import was confirmed.")
        if not current["is_active"]:
            raise RuntimeError("A matched medicine was deactivated after preview; no stock was imported.")
        if role != "admin":
            current_price = Decimal(current["selling_price"])
            maximum = (current_price * Decimal("1.5")).quantize(Decimal("0.01"))
            selling_price = Decimal(data["selling_price"])
            if selling_price < current_price or selling_price > maximum:
                raise RuntimeError(
                    "A medicine price changed after preview and now needs admin approval."
                )
    supplier_ids = {
        row["normalized_data"]["supplier_id"]
        for row in valid_rows if row["normalized_data"]["supplier_id"] is not None
    }
    active_suppliers = set()
    for group in chunks(list(supplier_ids), 500):
        placeholders = ",".join("%s" for _ in group)
        cursor.execute(
            "SELECT id FROM suppliers WHERE is_active = 1 "
            f"AND id IN ({placeholders}) FOR UPDATE",
            group,
        )
        active_suppliers.update(row["id"] for row in cursor.fetchall())
    if supplier_ids - active_suppliers:
        raise RuntimeError("A selected supplier became inactive after preview; no stock was imported.")

    batch_keys = set()
    batch_for_row = {}
    for row in valid_rows:
        data = row["normalized_data"]
        expiry = date.fromisoformat(data["expiry_date"])
        if expiry <= date.today():
            raise RuntimeError("A batch expiry date passed after preview; no stock was imported.")
        medicine_id = medicine_for_row[row["id"]]
        key = (medicine_id, normalise_key(data["batch_no"]))
        if key in batch_keys:
            raise RuntimeError("Duplicate medicine/batch rows were detected during confirmation.")
        batch_keys.add(key)
        batch_for_row[row["id"]] = (medicine_id, data["batch_no"])
    for group in chunks(list(batch_for_row.items()), 100):
        predicates, params = [], []
        for _, (medicine_id, batch_no) in group:
            predicates.append("(medicine_id=%s AND batch_no=%s)")
            params.extend((medicine_id, batch_no))
        cursor.execute(
            "SELECT id FROM medicine_batches WHERE " + " OR ".join(predicates) + " FOR UPDATE",
            params,
        )
        if cursor.fetchone() is not None:
            raise RuntimeError("A batch was added after preview and is now a duplicate; no stock was imported.")

    for group in chunks(update_values):
        cursor.executemany(
            "UPDATE medicines SET name=%s, generic_name=COALESCE(%s,generic_name), "
            "strength=COALESCE(%s,strength), form=COALESCE(%s,form), unit=%s, "
            "barcode_sku=COALESCE(%s,barcode_sku), selling_price=%s, "
            "min_stock_level=COALESCE(%s,min_stock_level), reorder_level=COALESCE(%s,reorder_level) "
            "WHERE id=%s",
            group,
        )

    batch_values = []
    for row in valid_rows:
        data = row["normalized_data"]
        medicine_id = medicine_for_row[row["id"]]
        batch_values.append((
            medicine_id, data["batch_no"], data["expiry_date"], data["purchase_price"],
            data["supplier_id"], data["received_date"], data["quantity"],
        ))
    for group in chunks(batch_values):
        cursor.executemany(
            "INSERT INTO medicine_batches (medicine_id, batch_no, expiry_date, purchase_price, "
            "supplier_id, received_date, quantity_received) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            group,
        )

    batch_ids = {}
    for group in chunks(list(batch_for_row.items()), 100):
        predicates = []
        params = []
        for _, (medicine_id, batch_no) in group:
            predicates.append("(medicine_id=%s AND batch_no=%s)")
            params.extend((medicine_id, batch_no))
        cursor.execute(
            "SELECT id, medicine_id, batch_no FROM medicine_batches WHERE "
            + " OR ".join(predicates),
            params,
        )
        found = {
            (int(item["medicine_id"]), normalise_key(item["batch_no"])): item["id"]
            for item in cursor.fetchall()
        }
        for row_id, key in group:
            batch_id = found.get((int(key[0]), normalise_key(key[1])))
            if batch_id is None:
                raise RuntimeError("An inserted batch could not be found during import.")
            batch_ids[row_id] = batch_id

    movement_values = []
    for row in valid_rows:
        data = row["normalized_data"]
        medicine_id = medicine_for_row[row["id"]]
        batch_id = batch_ids[row["id"]]
        notes = f"Import #{import_id}: {source_filename}"[:255]
        movement_values.append((
            batch_id, medicine_id, data["quantity"], import_id, row["id"],
            source_filename, notes, user_id,
        ))
    for group in chunks(movement_values):
        cursor.executemany(
            "INSERT INTO stock_movements (batch_id, medicine_id, movement_type, quantity_change, "
            "reference_type, reference_id, bulk_import_id, bulk_import_row_id, source_filename, notes, "
            "created_by) VALUES (%s,%s,'bulk_import',%s,'bulk_import',%s,%s,%s,%s,%s,%s)",
            group,
        )

    return {
        "created_count": len(medicines_to_create),
        "updated_count": len(updates),
        "skipped_count": len(rows) - len(valid_rows),
        "failed_count": 0,
    }
