# Data Integrity, Concurrency, Ledger, and Recovery Rules

This document establishes mandatory data integrity, numerical precision, concurrency control, ledger immutability, and disaster-recovery rules for `djangosystem`. Every rule cites its exact basis in the repository and `implementation_plan flaw fix.md` and specifies its current status (`[IMPLEMENTED]` or `[PLANNED: Gate X]`).

---

## 1. Database Engine and Schema Rules

### DR-01: Strict Environment-Driven `DATABASE_URL` and PostgreSQL 16 Standard
- **Status:** `[IMPLEMENTED]` (`djangosystem/settings.py#L86-L89`, `requirements.txt#L3`) / `[PLANNED: Gate 1/5]` (PostgreSQL cutover)
- **Rule:** `DATABASES['default']` must resolve solely from `env.db('DATABASE_URL')` with zero hardcoded fallback database paths or credentials in Python. `psycopg[binary]>=3.1.18` (`requirements.txt#L3`) is installed as the database driver. While Gate 0–1 development temporarily permits SQLite via `.env`, production and Gate 5 staging/deployment require PostgreSQL 16 so row-level `SELECT ... FOR UPDATE`, concurrent transactions, and database `CheckConstraint` clauses execute with real MVCC locking instead of SQLite file-level serialization.

### DR-02: Schema Constraints Preventing Negative Balances and Duplicate Inventory Buckets
- **Status:** `[IMPLEMENTED]` (`Inventory.unique_together` at `core/models.py#L457`) / `[PLANNED: Gate 2]` (Steps 2.1.2 & 2.4.5)
- **Rule:** Physical stock and line-item quantities must be enforced at the database schema level, not solely in Python `clean()` methods:
  - `Inventory` enforces `unique_together = ('product', 'location')` (`core/models.py#L457`) — `[IMPLEMENTED]`.
  - Database `CheckConstraint(condition=...)` guards must enforce `quantity_available >= 0` (`inv_available_non_negative`), `quantity_allocated >= 0` (`inv_allocated_non_negative`), and `quantity_allocated <= F('quantity_available')` (`inv_allocated_lte_available`) on `Inventory` (`core/models.py#L444-L445`), plus strict positivity (`quantity_ordered > 0`) on `SalesOrderItem` and `PurchaseOrderItem` so concurrent or raw writes cannot store negative inventory — `[PLANNED: Gate 2]`.

### DR-03: Canonical Status Enums and Removal of Redundant `Inventory.valuation`
- **Status:** `[PLANNED: Gate 2]` (Steps 2.1.8 & 2.3)
- **Rule:** All status choices (such as lowercase `SalesOrder.STATUS_CHOICES` at `core/models.py#L2442-L2448`) must be normalized to uppercase `models.TextChoices` with non-overlapping transition graphs, and the redundant stored `Inventory.valuation` column (`core/models.py#L448`) must be dropped in favor of computing valuation dynamically via `F('quantity_available') * F('unit_cost')` from locked `Inventory` rows so cached totals can never drift.

---

## 2. Numerical Precision Rules

### DR-04: Mandatory Fixed-Point `Decimal` Arithmetic (Zero `float()` Math)
- **Status:** `[IMPLEMENTED]` (`core/models.py#L2890-L2933`, `core/services/production_reconciliation.py`, `core/tests/factories.py`, `djangosystem/settings.py#L356-L357`) / `[PLANNED: Gate 1 / Gate 2]` (removing residual `float()` casts in `core/serializers.py` and `core/services/production_reconciliation.py#L320-L365`; automated CI grep / AST guard)
- **Rule:** All monetary amounts (base currency `KES` / `"KSh"`, `djangosystem/settings.py#L356-L357`), AVCO unit costs, BOM recipe quantities, production yields, scrap allowances, tax calculations, and invoice totals must use Python `decimal.Decimal` end-to-end. Using binary `float()`, unquoted float literals in arithmetic, or implicit float coercion is a code-review and test failure.

### DR-05: Field Widths and Deterministic `ROUND_HALF_UP` Quantization
- **Status:** `[IMPLEMENTED]` (`ROUND_HALF_UP` in `core/models.py#L2890-L2933` and `core/services/production_reconciliation.py`) / `[PLANNED: Gate 2]` (Steps 2.1.1 & 2.4.4)
- **Rule:**
  - Currency fields must be standardized to `DecimalField(max_digits=16, decimal_places=2)` (widening legacy narrower columns such as `FinanceEntry.amount` `max_digits=10` at `core/models.py#L3437`) — `[PLANNED: Gate 2]`.
  - Unit costs, AVCO rates, and BOM conversion ratios must use `DecimalField(max_digits=14, decimal_places=4)` or higher precision — `[PLANNED: Gate 2]`.
  - Line-item and invoice rounding must explicitly apply `ROUND_HALF_UP` quantization (`Decimal('0.01')` for currency, `Decimal('0.0001')` for unit ratios) rather than Python's default `ROUND_HALF_EVEN`: `Decimal('0.01')` currency quantization is `[IMPLEMENTED]` in `SalesInvoice` (`core/models.py#L2890-L2933`) and `production_reconciliation.py`, whereas 4-decimal AVCO unit-cost quantization (`COST_QUANT = Decimal('0.0001')` in `stock.receive()`, replacing current 2-decimal `unit_cost` quantization at `core/models.py#L382,443`) is `[PLANNED: Gate 2]` (Step 2.1.1).

### DR-06: Mandatory `price_per_unit` and Single AVCO Mutation Path
- **Status:** `[PLANNED: Gate 2]` (Steps 2.1.1 & 2.1.6) & `[PLANNED: Gate 4]` (Step 4.3 Slice B)
- **Rule:** Every stock receipt affecting valuation must supply a non-null, positive `Decimal` `price_per_unit`. Average Cost (AVCO) recalculation (`(old_qty * old_avco + recv_qty * unit_price) / (old_qty + recv_qty)`) may execute exclusively inside the centralized `core.services.stock.receive()` gateway under a row lock on the target `Inventory` record; ad-hoc views, signals, or admin actions must never recompute AVCO independently.

---

## 3. Concurrency and Transaction Rules

### DR-07: Deterministic `select_for_update().order_by('pk')` Locking Inside `transaction.atomic()`
- **Status:** `[IMPLEMENTED]` (sorted ascending `product_id` lock inside `transaction.atomic()` in `core/services/production_reconciliation.py#L106-L124`) / `[PLANNED: Gate 2]` (Steps 2.1.1–2.1.5 central `stock.py` service & location-scoped locking)
- **Rule:**
  1. Multi-row stock reservations, deductions, dispatches, and reconciliations must execute inside `transaction.atomic()`.
  2. Every batch lock on `Inventory` must explicitly sort by primary key (`Inventory.objects.select_for_update().order_by('pk')`, respecting `Inventory_id` at `core/models.py#L441`) via the centralized `stock.locked_inventory()` helper so concurrent workers acquire locks in identical global order and cannot deadlock.
  3. All stock lookup keys must use the composite `(product, location)` boundary (`core/models.py#L457`) rather than querying `product` alone.
  4. All callers outside `stock.py` (including `DispatchRecord._apply_stock_change` at `core/models.py#L2818` and `ProcurementOrder.save` at `core/models.py#L364`, which currently use the race-prone `select_for_update().get_or_create(...)` anti-pattern flagged by `CON-04`/`CON-05`, `Return.save` at `core/models.py#L3329-L3405`, and admin/MRPs) must migrate stock mutations to `stock.py` and `stock.locked_inventory()` in Gate 2.

### DR-08: External Error Logging Outside Rolled-Back Atomic Blocks
- **Status:** `[IMPLEMENTED]` (external `except` failure logging in `core/services/production_reconciliation.py#L379-L394` and `ProcessExecutionLog` at `core/models.py#L3480`) / `[PLANNED: Gate 2]` (uniform enforcement across `stock.py`, MRP, and billing services)
- **Rule:** Writing a `ProcessExecutionLog` (`PEL-XXXXX`) failure record inside a `transaction.atomic()` block that subsequently raises an exception rolls back the audit log along with the business transaction. Critical failure logging must catch exceptions outside the `atomic()` boundary (or persist via an independent connection/`on_commit` boundary) so failed stock or finance operations always leave a permanent `PEL-XXXXX` trace.

### DR-09: Safe Document Numbering and Signal Removal
- **Status:** `[IMPLEMENTED]` (`DocumentSequence.get_next_number()` at `core/models.py#L2385-L2423` for `SalesOrder`, `SalesInvoice`, `CreditNote`, `FinanceEntry`) / `[PLANNED: Gate 2]` (Step 2.2 for 8 remaining `.last()` generators; Step 2.1.10 for signal removal)
- **Rule:**
  - Sequential document identifiers must be allocated exclusively through `DocumentSequence.get_next_number()` (`core/models.py#L2385-L2423`), which locks the sequence row with `select_for_update()` inside an atomic block — `[IMPLEMENTED]` for 4 billing/GL models; `[PLANNED: Gate 2]` (Step 2.2) for the 8 remaining `.last()` generators (`WorkOrder`, `ProductionOrder`, `Product`, `Supplier`, `PurchaseOrder`, `DispatchRecord`, `MaterialVarianceRecord`, `Employee`).
  - Side-effect `post_save` signals (`core/signals.py#L6` on `Inventory`, `#L12` on `ProcurementOrder`, `#L18` on `ProductionOrder`) must be replaced with explicit service calls and `transaction.on_commit(...)` hooks (using `select_for_update(skip_locked=True)` for background notification/MRP work) so database rollbacks never trigger orphan stock or status side effects — `[PLANNED: Gate 2]` (Step 2.1.10).

---

## 4. Ledger Immutability and BOM Graph Integrity

### DR-10: Append-Only Ledger Models and Idempotent Financial Posting
- **Status:** `[IMPLEMENTED]` (partial: `SalesInvoice._sync_finance_entry` single `REVENUE` upsert on posted invoice at `core/models.py#L2943-L2955`) / `[PLANNED: Gate 2]` (Steps 2.1.7 & 2.4.2–2.4.6)
- **Rule:**
  1. `StockTransaction` (`core/models.py#L470`), `FinanceEntry` (`core/models.py#L3409`), and `ProcessExecutionLog` (`core/models.py#L3480`) are append-only ledger tables: historical rows must never be deleted or silently overwritten in place; corrections occur strictly via offsetting reversal entries (`[PLANNED: Gate 2]` / `[PLANNED: Gate 4]`).
  2. `SalesInvoice` posts a single `REVENUE` ledger entry only upon transitioning to posted/issued state (never in draft) — `[IMPLEMENTED]` at `core/models.py#L2943-L2955`; locking `SalesInvoice` via `transition()` to forbid `DRAFT` regression (`FIN-07`, `core/models.py#L2984`) is `[PLANNED: Gate 2]` (Step 2.4.6).
  3. `SalesInvoicePayments` (`core/models.py#L3138`, `save` at `#L3156-L3170`) currently creates duplicate `REVENUE`/`SALES` entries (`FIN-01`); migrating it to post strictly `RECEIPT` / `ACCOUNTS_RECEIVABLE` entries keyed on a nullable `payment` FK and synchronizing `SalesInvoice.update_payment_status()` (`core/models.py#L2974-L2990`) is `[PLANNED: Gate 2]` (Steps 2.4.2–2.4.3).
  4. `CreditNote` (`core/models.py#L3038`, `_sync_finance_entry` at `#L3075-L3089`) currently skips unlinked surplus notes (`if self.invoice_id:`) and collides on invoice FK; keying idempotently on `credit_note` FK and posting `CUSTOMER_CREDIT_LIABILITY` (`FIN-04`) is `[PLANNED: Gate 2]` (Step 2.4.3).
  5. `Return` (`core/models.py#L3314`, `save` at `#L3329-L3405`) must validate cumulative returned quantity against original dispatched quantity in `Return.clean()` with a `select_for_update()` lock on `DispatchRecord` (`FIN-08`) so returns cannot inflate inventory or credits beyond what was shipped — `[PLANNED: Gate 2]` (Step 2.1.7).

### DR-11: BOM Acyclicity and Depth Bounds
- **Status:** `[IMPLEMENTED]` (1-level `A -> A` and 2-node `A -> B -> A` checks in `BOMItem.clean()` at `core/models.py#L1615-L1626`) / `[PLANNED: Gate 2]` (Step 2.3)
- **Rule:** `BillOfMaterial` (`core/models.py#L1568`) and `BOMItem` (`core/models.py#L1609`) graphs must be strictly acyclic directed acyclic graphs (DAGs) with `MAX_BOM_DEPTH = 10`. Multi-hop indirect cycles (`A -> B -> C -> A`) must be rejected by full depth-first search (`assert_no_cycle()`) inside `BOMItem.clean()` and invoked on `save()` via `full_clean()`, replacing the current 1-hop and 2-node checks (`core/models.py#L1617-L1626`).

---

## 5. Backup, Restore Verification, Retention, and Nightly Reconciliation

### DR-12: Encrypted/Custom-Format Backups, Mandatory Restore Drills, and Ledger Retention
- **Status:** `[PLANNED: Gate 4/5]` (Gate 4 Step 4.5 & Gate 5 Steps 5.3, 5.4; `.gitignore#L7-L8` excludes local `db.sqlite3*` and `backup_*.json` from Git)
- **Rule:**
  1. **Nightly Backups:** PostgreSQL backups must run nightly via `pg_dump -Fc` using `~/.pgpass` credentials (never CLI password flags or `.env` leaks in cron logs), retained off-host or on separate storage (`backup_*.dump`).
  2. **Mandatory Restore Verification:** A backup is invalid unless a scheduled automated restore test (`pg_restore` into an isolated scratch database followed by `python manage.py check` and row-count parity verification) passes and reports success.
  3. **Diagnostic Pruning vs. Permanent Ledgers:** Operational cleanup (`purge_diagnostic_logs`) may prune transient debug/telemetry entries only past the retention window and must **never** delete or truncate `StockTransaction`, `FinanceEntry`, `SalesInvoice`, `CreditNote`, or `ProcessExecutionLog` (`PEL-XXXXX`) ledger records.

### DR-13: Single-Instance Nightly Inventory Reconciliation
- **Status:** `[PLANNED: Gate 4/5]` (Gate 4 Step 4.5 & Gate 5 Steps 5.4, 5.7)
- **Rule:** The `reconcile_inventory` management command must run nightly under an OS file lock (`flock`) to prevent overlapping runs. It compares current `Inventory.quantity_available` against the sum of immutable `StockTransaction` deltas per `(product, location)` and `Inventory.quantity_allocated` against open work-order reservations, logs any discrepancy at `ERROR` level with full product/location identifiers, and exits with a non-zero exit code so monitoring alerts operators immediately without silently auto-correcting stock balances.
