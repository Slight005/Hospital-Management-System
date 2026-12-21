# SLIGHT MEDICAL CENTRE

Flask system for triage and consultation guidance, pharmacy stock, patient records,
laboratory, billing and finance.

Neon PostgreSQL stores all application data, including staff accounts and the
activity log. Set `DATABASE_URL` to your Neon connection string. Do not commit
the connection string.

## First-time setup (Windows PowerShell)

```powershell
python -m venv venv
venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env        # then set DATABASE_URL and SECRET_KEY
```

Initialize the Neon database schema:

```powershell
python init_db.py
```

Create the first admin and start the app:

```powershell
flask --app run create-user admin "Your Name" admin
python run.py
```

Open http://127.0.0.1:5000

## Roles
admin, receptionist, clinical_officer, pharmacist, lab_technician, cashier.
Admin can open every section.

## Finance
The admin-only Finance page summarizes invoiced charges, collections by payment
method, stock purchases received, expenses, patient balances, supplier payables,
and stock valuation for a selected date range where applicable. Expenses can be
recorded by category, date, amount, and payment method. The operating result is
an estimate based on invoiced revenue, medicine cost of goods sold, and recorded
expenses; it does not include costs that have not been entered in the system.

Medicine sales are recorded on invoices when dispensed or sold over the counter.
They become cleared revenue only after the invoice is fully paid and an admin
confirms the clearance in Finance. The Finance medicine-sales page previews unpaid
lines separately; cleared lines are read-only and their invoice cannot be voided.
Pharmacists may raise an existing medicine selling price by up to 50% per edit.
Price decreases or larger increases are recorded for admin review and immediately
disable the submitting account. Approving a request applies its price and restores
that account; rejecting leaves it disabled until an admin reactivates it.

Re-apply the current database schema after updating the application:

```powershell
python apply_migration.py
```

`init_db.py` (also available as `apply_migration.py`) initializes the complete
schema and seed data. It refuses to run when the public schema already contains
tables; it does not migrate data from an existing MySQL database. Run it once
against a new, empty Neon database.
The older SQL files in `migrations/` are for the former MySQL deployment and must
not be applied to Neon.

To verify the workflow, create a prescription dispense and an over-the-counter
sale, check that both appear as awaiting payment in Finance, pay each invoice in
full, preview a clearance date, then confirm it. Check the clearance print page
and run Finance reconciliation for the sale dates. Part-paid invoices remain
awaiting payment and are listed as excluded in the preview.

## Laboratory
Laboratory staff maintain the test catalog, process requests, enter results, and
release printable reports. Clinical officers can request catalog tests from an
open visit; the request is numbered and its charges are added to that visit's
invoice in the same transaction. Released results are read-only. Unused catalog
tests can be deleted; tests referenced by lab requests are retained as inactive to
preserve clinical history. The catalog can be cleared in bulk under the same rule.

## Bulk stock import
Pharmacists and administrators can import stock from CSV or XLSX in Pharmacy >
Medicines > Import stock. Download a template, upload the completed file, review
the row-by-row validation preview, then explicitly choose to import valid rows.
Rows with errors are skipped; a CSV error report and import history are available.
Imports support up to 10,000 non-empty rows and 16 MB per file. A blank buying
price is recorded as 0.00 and shown as a warning. Existing medicines are matched
by barcode/SKU first, then case-insensitive medicine name, strength, and form.
Every saved batch creates a stock movement linked to its import record.

The initialized PostgreSQL schema includes bulk-import tables and metadata.

## Barcode stock receiving
Pharmacists and administrators can open Pharmacy > Scan stock in to receive a
delivery using a keyboard-mode barcode scanner or the camera on a supported
HTTPS browser. The camera decoder is served locally from the application; it
does not use a third-party CDN. GS1 GTIN, batch, and expiry fields are parsed
where available. Every saved scan session creates one batch and stock movement
per receiving-list row and is protected against repeated submissions.

The PostgreSQL schema includes barcode receiving support and the unique
medicine barcode/SKU index.

Focused automated tests:

```powershell
python -m unittest tests.test_barcode_scanning
```

Manual barcode receiving checklist:

1. Scan a known medicine and confirm its details and recent buying price appear.
2. Scan an unknown medicine, register it, then confirm the barcode is saved.
3. Scan the same barcode and batch twice; confirm the receiving quantity increments.
4. Scan a GS1 DataMatrix label and confirm its batch and expiry are prefilled.
5. Save the session and confirm each batch and "Barcode scan" movement appears in stock history.
6. Double-click Save all or repeat the same save request; confirm stock is added only once.

## Triage
Clinical officers can select a patient in Triage to start or continue an open visit.
Assessment, category, vital signs, assistance, referral and monitoring entries are
saved with that patient's visit record.

## Consultation
Clinical officers can select a patient in Consultation to start or continue an open
visit. The Consultation form records clinical notes, investigations, vital signs and
priority on that patient's visit record. The queue tracks awaiting consultation,
awaiting investigation, investigation completed and visit completed. Lab requests
advance visits to investigation; releasing every requested report completes that
stage. A diagnosis is required to complete a visit. Reopening a completed visit
requires an adjustment reason and records the action in the audit log. The
consultation assessment follows the clinical sequence of chief complaint, HPI,
past medical and surgical history, pre-medication, general and local examination,
impression, departmental requests and drug orders.

The PostgreSQL schema includes visit workflow, adjustment reason, local
examination and surgical history fields.

## Staff administration
Administrators can create staff sign-in accounts, assign roles, update account
names and usernames, reset passwords, deactivate/reactivate accounts, delete
accounts, and review the latest activity log. Deleting an account disables sign-in
and removes its password hash while retaining the staff identity for audit history.
New and reset passwords must contain at least 12 characters. The system prevents
administrators from removing their own admin access or deleting/deactivating the
last active administrator.

Administrators can delete a patient record only when it has no visit, laboratory,
or invoice history. Historical patient records are protected from deletion to
preserve clinical and financial records.

## Rules the code follows
- Stock is a ledger: change it only by adding rows to `stock_movements`.
- Get document numbers with `next_doc_no()` inside a `transaction()`.
- Call `audit()` after important actions.
