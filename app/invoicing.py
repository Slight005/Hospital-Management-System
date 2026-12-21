"""Shared invoice helpers. Pharmacy, laboratory and billing all add charges through these,
so a visit ends up with one invoice. Call them inside a transaction() block."""
from .numbering import next_doc_no


def create_invoice(cur, patient_id, visit_id, walk_in_name, user_id):
    invoice_no = next_doc_no(cur, "invoice")
    cur.execute(
        "INSERT INTO invoices (invoice_no, patient_id, walk_in_name, visit_id, created_by) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (invoice_no, patient_id, walk_in_name, visit_id, user_id))
    return cur.fetchone()["id"], invoice_no


def get_or_create_visit_invoice(cur, patient_id, visit_id, user_id):
    """Return the visit's invoice id, creating the invoice if it does not exist yet."""
    cur.execute("SELECT id FROM visits WHERE id = %s FOR UPDATE", (visit_id,))
    if cur.fetchone() is None:
        raise ValueError("The visit could not be found.")
    cur.execute("SELECT id FROM invoices WHERE visit_id = %s AND status <> 'void' "
                "ORDER BY id DESC LIMIT 1 FOR UPDATE", (visit_id,))
    row = cur.fetchone()
    if row:
        return row["id"]
    return create_invoice(cur, patient_id, visit_id, None, user_id)[0]


def add_item(cur, invoice_id, item_type, description, quantity, unit_price,
             medicine_id=None, batch_id=None, lab_request_test_id=None):
    cur.execute(
        "INSERT INTO invoice_items (invoice_id, item_type, medicine_id, batch_id, lab_request_test_id, "
        "description, quantity, unit_price) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (invoice_id, item_type, medicine_id, batch_id, lab_request_test_id,
         description, quantity, unit_price))
    return cur.fetchone()["id"]


def recalculate(cur, invoice_id):
    """Refresh the invoice totals and status from its lines. Returns the new total."""
    cur.execute("SELECT COALESCE(SUM(line_total), 0) AS subtotal FROM invoice_items WHERE invoice_id = %s",
                (invoice_id,))
    subtotal = cur.fetchone()["subtotal"]
    cur.execute("SELECT discount_amount, amount_paid FROM invoices WHERE id = %s FOR UPDATE", (invoice_id,))
    inv = cur.fetchone()
    total = subtotal - inv["discount_amount"]
    if inv["amount_paid"] <= 0:
        status = "unpaid"
    elif inv["amount_paid"] >= total:
        status = "paid"
    else:
        status = "partial"
    cur.execute("UPDATE invoices SET subtotal = %s, total = %s, status = %s WHERE id = %s",
                (subtotal, total, status, invoice_id))
    return total
