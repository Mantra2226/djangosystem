# Security & Engineering Governance Rules (`djangosystem`)

**Repository:** `djangosystem` (Glass Putty & Paint Manufacturing ERP / MES / WMS)  
**Baseline Branch:** `hardening/gate-1` (Gate 0 lockdown complete; Step 0.2 PostgreSQL migration deferred)  
**Enforcement Scope:** Every pull request, model/service refactor, admin customization, and Gate 4 vertical form slice.

---

## 1. Secrets & Environment

### SR-01 — Environment-Only Secrets & Database DSN
`SECRET_KEY` and `DATABASES['default']` in `djangosystem/settings.py` MUST be loaded strictly from environment variables via `env('SECRET_KEY')` and `env.db('DATABASE_URL')` with **zero default/fallback values** in Python source code so misconfigured deployments fail fast on boot. `.env`, `*.env`, `db.sqlite3*`, and `backup_*.json` MUST remain excluded in `.gitignore` and never tracked by Git.
- **Status:** `[IMPLEMENTED]` (`djangosystem/settings.py:23,88`; `.gitignore:7-12`).

### SR-02 — Fail-Closed Debug & Explicit Host Allowlist
`DEBUG` MUST default to `False` (`env.bool('DEBUG', default=False)`) with no chained legacy environment variable fallbacks (`DJANGO_DEBUG`) and no hardcoded `DEBUG = True` overrides. `ALLOWED_HOSTS` MUST use `env.list('ALLOWED_HOSTS', default=['127.0.0.1', 'localhost'])` and MUST NEVER contain the wildcard `['*']`.
- **Status:** `[IMPLEMENTED]` (`djangosystem/settings.py:24-25`; verified by `python manage.py check --deploy` with `DEBUG=False`).

### SR-03 — OS-Portable Configuration
`djangosystem/settings.py` and all application modules MUST NOT import Windows-specific stdlib modules (`nt`, `winreg`, `msvcrt`) or hardcode Windows path literals, ensuring identical startup on Windows development hosts and Linux production/CI containers.
- **Status:** `[IMPLEMENTED]` (`nt` import removed at `djangosystem/settings.py:13`); automated Linux Ubuntu CI verification `[PLANNED: Gate 5]` (`implementation_plan flaw fix.md` Step 5.1 `.github/workflows/ci.yml`).

---

## 2. HTTP & Transport Hardening

### SR-04 — Production Secure Cookie & HSTS Enforcement
Whenever `not DEBUG`, `djangosystem/settings.py` MUST enforce `SESSION_COOKIE_SECURE = True`, `CSRF_COOKIE_SECURE = True`, `SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')`, and `SECURE_HSTS_SECONDS = 3600` (or higher). Once Nginx TLS termination is live in staging/production, `SECURE_SSL_REDIRECT = True` MUST be uncommented and enabled.
- **Status:** Cookie/HSTS flags `[IMPLEMENTED]` (`djangosystem/settings.py:149-155`); `SECURE_SSL_REDIRECT = True` `[PLANNED: Gate 5]` (Step 5.2).

### SR-05 — Prohibition of Cleartext HTTP Basic Authentication
`rest_framework.authentication.BasicAuthentication` MUST NOT appear in `REST_FRAMEWORK['DEFAULT_AUTHENTICATION_CLASSES']` or any DRF viewset `authentication_classes`. Operator and back-office UI requests MUST authenticate via `SessionAuthentication` protected by CSRF verification.
- **Status:** `[IMPLEMENTED]` (`djangosystem/settings.py:136-139`; verified by `core/tests/test_sales_billing_api.py::SalesBillingAPITests.test_unauthenticated_request_rejected`).

### SR-06 — Brute-Force Login Lockout & Request Throttling
Login endpoints (`/login/`, `/admin/login/`) MUST enforce rate-limited account lockout via `django-axes` after repeated failed attempts. If any external scanner or machine-to-machine API is introduced in the future, `DEFAULT_THROTTLE_CLASSES` and `DEFAULT_THROTTLE_RATES` MUST be configured before merge.
- **Status:** `[PLANNED: Gate 5]` (Step 5.6).

---

## 3. State-Changing Route Guards (POST + CSRF + Permission)

### SR-07 — Strictly POST-Only State Mutations
Every view, custom admin route, or form endpoint that creates, updates, deletes, allocates stock, downscales batches, authorizes overrides, or confirms invoices MUST reject `GET`/`HEAD` requests with HTTP `405 Method Not Allowed` (`@require_POST`, `@method_decorator(require_POST)`, `FormView`, or DRF write actions) and MUST read parameters solely from `request.POST` or validated request payloads—never `request.GET`.
- **Status:** Resolve routes `[IMPLEMENTED]` (`core/views.py:116-136`, `core/admin.py:782-928,2721-2827`). Residual GET-callable admin action routes (`evaluate_mrp_view` at `core/admin.py:929`, `confirm_order_view` at `core/admin.py:1927`, `start_production_view` at `core/admin.py:2741`, `check_stock_resume_view` at `core/admin.py:2829`) `[PLANNED: Gate 3 / Gate 4]` (Steps 3.3, 4.2–4.3).

### SR-08 — Mandatory CSRF Tokens & Valid Non-Nested HTML5 Forms
`@csrf_exempt` is strictly prohibited across the entire codebase (`core/` and `djangosystem/`). Admin templates and inline/readonly renderers invoking state-changing endpoints MUST NEVER use `<a href="...">` GET links and MUST NEVER nest `<form>` tags inside Unfold's `<form id="*_form">`; standalone forms MUST live outside outer forms (for example `{% block form_before %}`), and controls inside an outer admin form MUST use `<button type="submit" formaction="..." formmethod="post" formnovalidate>` inheriting the outer `{% csrf_token %}`.
- **Status:** `[IMPLEMENTED]` (`core/views.py:1-15`, `core/admin.py:615-616,1360-1399`, `templates/admin/core/workorder/change_form.html:14-35,55,126-187`; verified by `core/tests/test_core.py::test_mrp_resolve_action_csrf_exempt_and_execution` and `core/tests/test_admin_actions.py`).

### SR-09 — Explicit Permission Guards & Maker-Checker Separation
Every function view, class-based view, and custom admin view MUST enforce explicit Django model or custom permissions via `@permission_required(..., raise_exception=True)`, `PermissionRequiredMixin` (`raise_exception = True`), or `request.user.has_perm(...)` raising `PermissionDenied`. Authorization MUST rely solely on role `Group` memberships provisioned by `setup_roles`—never on `user.is_staff` alone. Financial and inventory approvals (PO approval and stock adjustments) MUST enforce `approved_by != created_by` in `clean()`.
- **Status:** Interim permission guards on resolve routes and model permissions `core.can_start_production` / `core.can_resolve_shortage` on `WorkOrder` (`core/models.py:1557-1560`) and `core.can_confirm_sales_order` on `SalesOrder` (`core/models.py:2583-2585`) `[IMPLEMENTED]` (`core/views.py:117`, `core/admin.py:785-918,2724-2820`). Extending `can_resolve_shortage` to `ProductionOrder` / `mrp_resolve_action`, adding new permissions (`can_approve_over_delivery`, `can_adjust_stock`, `view_financial_reports`), `setup_roles` command, removal of `is_staff` / `@staff_member_required` bypasses in `core/permissions.py:80` and `core/views.py:73,220,273,411`, and maker-checker enforcement `[PLANNED: Gate 3]` (Steps 3.1–3.5).

---

## 4. API, Domain & Admin Surface Lockdown

### SR-10 — Default-Deny URL Perimeter
Every URL pattern registered in `djangosystem/urls.py` and `core/urls.py` outside `PUBLIC_PREFIXES = ('/login/', '/accounts/login/', '/admin/login/', '/admin/logout/', '/static/')` MUST reject anonymous `GET` and `POST` requests with `403`, `404`, `405`, or a `302` redirect to the login page. Unused legacy views and unauthenticated JSON endpoints MUST be deleted rather than kept dormant.
- **Status:** `[IMPLEMENTED]` (`core/views.py`, `core/urls.py`; verified by `core/tests/test_security.py::AnonymousAccessTest`).

### SR-11 — Single Stock Mutation Service, Deterministic Locking & DB Constraints
No module outside `core/services/stock.py` may directly write `Inventory.quantity_available`, `Inventory.quantity_allocated`, or `Inventory.unit_cost`. All multi-row inventory locking MUST occur inside `transaction.atomic()` using `select_for_update()` in deterministic ascending primary-key (`order_by('pk')` / sorted `product_id`) order, keyed on `(product, location)`. Sequential document codes MUST use `DocumentSequence.get_next_number()` inside the caller's atomic transaction—never `.last()` increments. Staging and production MUST run on PostgreSQL 16 (never SQLite) with non-negative `CheckConstraint`s enforced at the database level.
- **Status:** Sorted locking in `ProductionReconciliationEngine` `[IMPLEMENTED]` (`core/services/production_reconciliation.py:106-113`). `core/services/stock.py`, `Inventory` DB `CheckConstraint`s, `DocumentSequence` migration for all 8 generators, `NoDirectStockWritesTest`, and PostgreSQL cutover `[PLANNED: Gate 1]` / `[PLANNED: Gate 2]` (Steps 2.1, 2.2, deferred Step 0.2).

### SR-12 — Strict Decimal Arithmetic & Ledger Immutability
All monetary amounts (`price_per_unit`, `unit_price`, `selling_price`, `FinanceEntry.amount`), AVCO `unit_cost`, BOM `quantity_required`, and stock quantities MUST use `Decimal` (`max_digits=16, decimal_places=2` for money; `max_digits=14, decimal_places=4` for quantities/ratios) with zero `float()` arithmetic or serialization. Posted `SalesInvoice` records are immutable (corrections require `CreditNote`), and payments MUST post strictly as `RECEIPT`/`ACCOUNTS_RECEIVABLE` (never `REVENUE`).
- **Status:** `Decimal` arithmetic in `ProductionReconciliationEngine`, `SalesInvoice`, and `core/tests/factories.py` `[IMPLEMENTED]`. Field widening, double-revenue fix, invoice state machine, and eliminating residual `float()` serialization casts in `core/serializers.py` and `core/services/production_reconciliation.py:320-365` `[PLANNED: Gate 1 / Gate 2]` (Steps 1.2, 2.4).

### SR-13 — Bounded Queries, Pagination & Signal Discipline
Every list view and API ViewSet MUST paginate (`paginate_by = 50` / DRF `PAGE_SIZE = 50`) or enforce explicit date bounds. `post_save` signals MUST NEVER execute cascading cross-model writes or recursive MRP evaluations; post-commit follow-up triggers MUST use `transaction.on_commit()` with `select_for_update(skip_locked=True)` and explicit re-entrancy guards.
- **Status:** Removing `Inventory` `post_save` signal (`core/signals.py:6`) `[PLANNED: Gate 2]` (Step 2.1.10); list pagination and query bounding `[PLANNED: Gate 4]` (Steps 4.2, 4.3 Slice E).

---

## 5. Error Handling & Logging Hygiene

### SR-14 — Zero Raw Exception Leakage in HTTP Responses
`ApiExceptionMiddleware.process_exception` (`core/middleware.py:82-85`) and all custom HTTP handlers MUST NOT return raw `str(exception)`, stack traces, SQL strings, or filesystem paths in HTTP `500` JSON or HTML responses. Unhandled exceptions MUST be logged server-side and return a sanitized error message.
- **Status:** `[PLANNED: Gate 4]` / `[PLANNED: Gate 5]`.

### SR-15 — Immutable Audit Trails & Transaction-Safe Failure Logging
`ProcessExecutionLog` (`PEL-XXXXX`), `StockTransaction`, and `FinanceEntry` are append-only audit ledgers. `ProcessExecutionUserMiddleware` (`core/middleware.py:90-108`) MUST bind and reset the `ContextVar` user token in a `try...finally` block. Error audit logs that must persist when a business operation aborts MUST be written **outside** the rolled-back `transaction.atomic()` block. Automated cleanup commands (`purge_diagnostic_logs`) MUST NEVER delete `StockTransaction`, `FinanceEntry`, or `ProcessExecutionLog` rows.
- **Status:** `ContextVar` `try...finally` isolation, `PEL-XXXXX` logging, and external `except` failure logging in `ProductionReconciliationEngine` `[IMPLEMENTED]` (`core/middleware.py:104-108`; `core/services/production_reconciliation.py:379-394`; `core/tests/test_process_execution_logging.py`); uniform external error logging across new `stock.py` / billing services `[PLANNED: Gate 2]`; `purge_diagnostic_logs` command `[PLANNED: Gate 4]` (Step 4.5).

### SR-16 — Structured Logging & Prohibition of `print()`
`print(...)` calls are prohibited in `core/models.py`, `core/views.py`, `core/admin.py`, `core/middleware.py`, and `core/services/*.py` (stdout output is reserved for CLI management commands using `self.stdout.write`). Runtime diagnostics MUST use `logging.getLogger(__name__)` routed to Django's `RotatingFileHandler` configuration.
- **Status:** `[PLANNED: Gate 4]` (Step 4.4) and `[PLANNED: Gate 5]` (Step 5.5).

---

## 6. Dependency & CI Controls

### SR-17 — Explicit Dependency Pinning & Migration Drift Gate
All runtime and test packages MUST be declared in `requirements.txt` with explicit version constraints. Every branch MUST pass `python manage.py makemigrations --check --dry-run` with zero pending unmigrated model changes before merge.
- **Status:** `requirements.txt` pinning (`psycopg[binary]`, `factory-boy`) `[IMPLEMENTED]`; automated PR check `[PLANNED: Gate 5]` (Step 5.1).

### SR-18 — Linux + PostgreSQL 16 CI Verification Gate
Continuous Integration (`.github/workflows/ci.yml`) MUST execute on `ubuntu-latest` backed by `postgres:16` with `DEBUG='False'`, running `python manage.py check --deploy`, `python manage.py makemigrations --check --dry-run`, and the full `python manage.py test` suite (including `AnonymousAccessTest`, `NoDirectStockWritesTest`, `RoleMatrixTest`, and multi-threaded `TransactionTestCase` suites).
- **Status:** `[PLANNED: Gate 5]` (Step 5.1).

---

## 7. Code Review Rejection Triggers

Any diff containing one or more of the following patterns MUST be **rejected immediately** during code audit:

| Trigger ID | Rejected Pattern / Anti-Pattern | Detection Command / Review Check | Violated Rule(s) | Severity |
| :--- | :--- | :--- | :--- | :--- |
| **RT-01** | Any use of `@csrf_exempt` or importing `csrf_exempt` | `Select-String -Path core\*.py,djangosystem\*.py -Pattern "csrf_exempt"` | `SR-08` | Critical |
| **RT-02** | Hardcoded `DEBUG = True`, `ALLOWED_HOSTS = ['*']`, or fallback `SECRET_KEY` / `DATABASE_URL` in Python | `Select-String -Path djangosystem\settings.py -Pattern "DEBUG\s*=\s*True\|\['\*'\]\|default=.*(insecure\|sqlite)"` | `SR-01`, `SR-02` | Critical |
| **RT-03** | Windows-specific stdlib imports (`from nt import`, `import winreg`) | `Select-String -Path core\*.py,djangosystem\*.py -Pattern "\b(nt\|winreg\|msvcrt)\b"` | `SR-03` | High |
| **RT-04** | `BasicAuthentication` enabled in DRF settings or ViewSets | `Select-String -Path djangosystem\settings.py,core\*.py -Pattern "BasicAuthentication"` | `SR-05` | High |
| **RT-05** | State-mutating view accepting `GET` or reading `request.GET` | Inspect view decorators (`@require_POST` / `HttpResponseNotAllowed(['POST'])`) and `request.GET` usage | `SR-07` | Critical |
| **RT-06** | `<a href="...">` pointing to a mutating action, or nested `<form>` inside `{% block form_top %}` | `Get-ChildItem templates,core\templates -Recurse -Filter *.html \| Select-String -Pattern "<a[^>]*resolve\|block form_top"` | `SR-08` | High |
| **RT-07** | Authorization gated on `@staff_member_required` or `is_staff` instead of explicit permission codenames / `Group` roles | `Select-String -Path core\*.py -Pattern "staff_member_required\|\.is_staff"` | `SR-09` | High |
| **RT-08** | Route added without rejecting unauthenticated `GET`/`POST` | Execution failure of `core/tests/test_security.py::AnonymousAccessTest` | `SR-10` | Critical |
| **RT-09** | Direct assignment/mutation of `quantity_available`, `quantity_allocated`, or `unit_cost` outside `core/services/stock.py` | `NoDirectStockWritesTest` (`quantity_(available\|allocated)\s*[-+]?=`) | `SR-11` | Critical |
| **RT-10** | `select_for_update()` outside `transaction.atomic()`, without ascending `.order_by('pk')`, or chained `.select_for_update().get_or_create()` | Review all `select_for_update(` call sites in `core/` | `SR-11` | High |
| **RT-11** | `float(...)` cast or floating-point arithmetic on prices, costs, BOM ratios, or stock quantities | `Select-String -Path core\*.py,core\*\*.py -Pattern "\bfloat\("` | `SR-12` | High |
| **RT-12** | Mutating `SalesInvoice` after `POSTED`, or creating `FinanceEntry(entry_type='REVENUE')` from payment handlers | Review `SalesInvoice`, `SalesInvoicePayments`, and `billing_services.py` diffs | `SR-12` | Critical |
| **RT-13** | Sequential code generation using `.last()` + `+ 1` instead of `DocumentSequence.get_next_number()` | `Select-String -Path core\*.py -Pattern "\.last\(\)"` in save/number helpers | `SR-11` | Critical |
| **RT-14** | `post_save` signal triggering multi-model writes or MRP evaluation | Review `core/signals.py` | `SR-13` | High |
| **RT-15** | Returning `str(exception)` in HTTP 500 JSON responses, or adding `print(` in non-command runtime Python files | `Select-String -Path core\*.py,core\services\*.py -Pattern "print\("` | `SR-14`, `SR-16` | High |
