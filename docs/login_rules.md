# Login, Session, and Access Control Rules

This document defines binding authentication, session management, brute-force protection, role-based access control (RBAC), and maker-checker rules for the `djangosystem` ERP/MES/WMS. Every rule is grounded in the current repository and `implementation_plan flaw fix.md` and carries an explicit implementation tag (`[IMPLEMENTED]` or `[PLANNED: Gate X]`).

---

## 1. Authentication Mechanisms

### LR-01: Session-Only Authentication (Zero BasicAuth)
- **Status:** `[IMPLEMENTED]` (`djangosystem/settings.py#L136-L142`)
- **Rule:** All REST API endpoints (`DRF`) and browser routes must authenticate exclusively via `rest_framework.authentication.SessionAuthentication` paired with Django's session middleware (`IsAuthenticated` default permission). `BasicAuthentication` is permanently prohibited because it bypasses CSRF protections and transmits raw credentials on every request.
- **Verification:** `AnonymousAccessTest` (`core/tests/test_security.py#L24-L37`) asserts that unauthenticated API calls are rejected (HTTP `403` from `SessionAuthentication` or `302` redirect to `LOGIN_URL` on browser routes).

### LR-02: Central Login Entry Point and Closed Default Surface
- **Status:** `[IMPLEMENTED]` (`djangosystem/settings.py#L362-L364`, `core/urls.py#L16-L21`, `core/tests/test_security.py#L6-L47`)
- **Rule:** User authentication enters exclusively through `/login/` (`LOGIN_URL = "login"`, using Django's `LoginView.as_view(template_name="registration/login.html")`) or `/admin/login/`. Only paths matching `PUBLIC_PREFIXES` (`('/login/', '/accounts/login/', '/admin/login/', '/admin/logout/', '/static/')`) may respond without an authenticated session. Successful login redirects to `LOGIN_REDIRECT_URL = "/"`, and logout redirects to `LOGOUT_REDIRECT_URL = "login"`.
- **Verification:** `AuthenticatedLandingPagesTest` (`core/tests/test_security.py#L40-L47`) verifies authenticated rendering of `/` and `/index/` (`HTTP 200`), while `AnonymousAccessTest` verifies closed-by-default behavior for non-public URLs.

### LR-03: Thread-Safe Request User Attribution in Audit Context
- **Status:** `[IMPLEMENTED]` (`djangosystem/settings.py#L52`, `core/middleware.py#L90-L108`)
- **Rule:** `ProcessExecutionUserMiddleware` binds the authenticated `request.user` into a context variable (`ContextVar`) before view dispatch and clears it inside a `finally` block using the token returned by `.set()`. Downstream `ProcessExecutionLog` (`PEL-XXXXX`) writes must derive the acting user from this context or explicit service parameters rather than unverified client payload fields.

---

## 2. Session Security

### LR-04: Secure Cookie and Transport Flags in Non-Debug Environments
- **Status:** `[IMPLEMENTED]` (`djangosystem/settings.py#L149-L155`) / `[PLANNED: Gate 5]` (Step 5.2)
- **Rule:** When `DEBUG=False`, Django must enforce:
  - `SESSION_COOKIE_SECURE = True` (`djangosystem/settings.py#L150`) — `[IMPLEMENTED]`
  - `CSRF_COOKIE_SECURE = True` (`djangosystem/settings.py#L151`) — `[IMPLEMENTED]`
  - `SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')` (`djangosystem/settings.py#L152`) — `[IMPLEMENTED]`
  - `SECURE_HSTS_SECONDS = 3600` (`djangosystem/settings.py#L153`) — `[IMPLEMENTED]`
  - `SESSION_COOKIE_HTTPONLY = True` (active via Django 5.2 global default; explicit `settings.py` pin optional during HTTPS cutover) — `[IMPLEMENTED]` (Django default)
  - `SECURE_SSL_REDIRECT = True` (currently commented at `djangosystem/settings.py#L155` pending end-to-end TLS termination in Step 5.2) — `[PLANNED: Gate 5]`

### LR-05: POST-Only CSRF-Protected Logout and State Transitions
- **Status:** `[IMPLEMENTED]` (`core/urls.py#L21`, `djangosystem/settings.py#L50`, `core/views.py#L116-L118`, `core/admin.py#L781-L928`, `core/admin.py#L2720-L2827`)
- **Rule:** Logout (`/logout/` via `LogoutView`) and all state-mutating views (`mrp_resolve_action`, admin `action_resolve_*`, `resolve_item_*`, `resolve_shortage_view`, `top_up_bulk_view`, `downscale_target_view`, `hold_for_existing_view`) must reject `GET` requests (`HTTP 405`) and require a valid CSRF token verified by `CsrfViewMiddleware`.
- **Gap Note:** Residual `GET`-callable admin state transitions (`evaluate_mrp_view` at `core/admin.py#L929`, `confirm_order_view` at `core/admin.py#L1927`, `start_production_view` at `core/admin.py#L2741`, and `check_stock_resume_view` at `core/admin.py#L2829`) remain open until Gate 3 / Gate 4 hardening (`[PLANNED: Gate 3 / Gate 4]`, Steps 3.3, 4.2–4.3).

### LR-06: Terminal Session Timeout and Activity Expiry
- **Status:** `[PLANNED: Gate 5]` (Step 5.2 / Step 5.6)
- **Rule:** Idle shop-floor and office sessions must expire automatically via bounded `SESSION_COOKIE_AGE` and `SESSION_EXPIRE_AT_BROWSER_CLOSE` settings in non-debug deployments, forcing re-authentication at shift changes or unattended terminals.

---

## 3. Password Policy and Brute-Force Lockout Controls

### LR-07: Django Password Complexity Validators
- **Status:** `[IMPLEMENTED]` (`djangosystem/settings.py#L95-L108`)
- **Rule:** All user passwords set through Django auth or admin workflows must pass all four configured validators in `AUTH_PASSWORD_VALIDATORS`:
  1. `UserAttributeSimilarityValidator`
  2. `MinimumLengthValidator`
  3. `CommonPasswordValidator`
  4. `NumericPasswordValidator`

### LR-08: Brute-Force Rate Limiting and Lockout
- **Status:** `[PLANNED: Gate 5]` (Step 5.6)
- **Rule:** Both `/login/` and `/admin/login/` must be protected by `django-axes` (or equivalent persistent lockout tracker) enforcing a failed-attempt threshold (`AXES_FAILURE_LIMIT`), cooloff window (`AXES_COOLOFF_TIME`), and dual-key tracking across username and source IP address. Lockouts and resets must be logged in audit trails without revealing account existence in HTTP responses.

---

## 4. Role-Based Access Control (RBAC) Matrix

### LR-09: Group-Based Permission Enforcement (Ban Generic `is_staff` Checks)
- **Status:** `[IMPLEMENTED]` (partial: `core.change_productionorder` on `core/views.py#L117` and `core/admin.py#L781-L928`; `core.can_resolve_shortage` on `core/admin.py#L2720-L2827`) / `[PLANNED: Gate 3]` (Steps 3.1–3.3)
- **Rule:** Authorization decisions must evaluate explicit Django `Group` memberships and `user.has_perm(...)` / DRF `DjangoModelPermissions` checks. Generic `is_staff` or `@staff_member_required` checks are disallowed for sensitive operational, financial, and export routes:
  - Current legacy `@staff_member_required` gates (`po_products_json` at `core/views.py#L73-L74`, `reports_dashboard_view` at `core/views.py#L220-L221`, `export_financial_analytics_excel` at `core/views.py#L273-L274`, `export_shopfloor_analytics_excel` at `core/views.py#L411-L412`) and the `is_staff` GET bypass in `IsSalesOrBillingStaff` (`core/permissions.py#L80`) must be replaced with explicit capability permissions in Gate 3. Additionally, `IsShopFloorOperatorOrSupervisor` (`core/permissions.py#L39`) references `'Shop-Floor Operator'` (hyphenated) and must be aligned to `'Shop Floor Operator'` from `setup_roles` in Gate 3 Steps 3.2–3.3.

### LR-10: Custom Operational and Financial Permissions
- **Status:** Mixed (`[IMPLEMENTED]` / `[PLANNED: Gate 3]`)

| Permission Codename | Model Anchor | Purpose | Status |
| :--- | :--- | :--- | :--- |
| `core.can_start_production` | `WorkOrder` (`core/models.py#L1557-L1560`) | Authorize launching production runs and consuming raw materials | `[IMPLEMENTED]` |
| `core.can_resolve_shortage` | `WorkOrder` (`core/models.py#L1557-L1560`) | Authorize shortage resolution paths (downscale, top-up bulk, hold, child build) | `[IMPLEMENTED]` on `WorkOrder`; `[PLANNED: Gate 3]` on `ProductionOrder` / `mrp_resolve_action` (Steps 3.1, 3.3) |
| `core.can_confirm_sales_order` | `SalesOrder` (`core/models.py#L2583-L2585`) | Transition sales orders to confirmed status | `[IMPLEMENTED]` |
| `core.view_financial_reports` | `FinanceEntry` (Step 3.1) | Access financial dashboards and Excel financial analytics exports | `[PLANNED: Gate 3]` |
| `core.can_approve_over_delivery` | `ProcurementOrder` / `DispatchRecord` (Step 3.1) | Authorize over-delivery tolerance exceptions during receiving or dispatch | `[PLANNED: Gate 3]` |
| `core.can_adjust_stock` | `Inventory` / `StockTransaction` (Step 3.1) | Create manual inventory adjustments and stock write-offs | `[PLANNED: Gate 3]` |

### LR-11: Seven-Role Operational vs. Django Unfold Admin Matrix
- **Status:** `[PLANNED: Gate 3]` (Step 3.2 `setup_roles` management command) & `[PLANNED: Gate 4]` (High-speed operational HTML/CSS forms)
- **Rule:** Users must be assigned strictly via the seven canonical `Group` roles defined in Gate 3 Step 3.2. Least privilege separates high-speed shop-floor forms (`[PLANNED: Gate 4]`) from full back-office Django Unfold Admin access:

| Role (`Group`) | Operational HTML Flows (`Gate 4`) | Django Unfold Admin Access (`Gate 3`) | Explicit Prohibitions |
| :--- | :--- | :--- | :--- |
| `Shop Floor Operator` | Execute assigned production runs, record batch yields/scrap (`[PLANNED: Gate 4]`) | Restricted: no direct `Inventory`, `FinanceEntry`, `ProcurementOrder`, or `SalesInvoice` edits | Cannot resolve shortages, confirm sales orders, approve POs, or view financial reports |
| `Warehouse Clerk` | Fast GRN receiving, dispatch execution, bin transfers (`[PLANNED: Gate 4]`) | View-only reference on products/locations; operational stock actions | Cannot approve own adjustments (`LR-12`), edit AVCO costs directly, or view `FinanceEntry` |
| `Procurement Officer` | PO creation and supplier GRN coordination | Manage `ProcurementOrder`, `Supplier`, raw material master data | Cannot self-approve POs (`LR-12`) or post customer `SalesInvoice` / `FinanceEntry` |
| `Sales Representative` | Sales order entry and customer quote intake | Manage `Customer`, `SalesOrder` (limited by `can_confirm_sales_order`), `DispatchRecord` viewing | Cannot modify `FinanceEntry`, `SalesInvoicePayments`, or raw-material `Inventory` |
| `Billing Officer` | Invoice issuance, payment receipt posting, credit notes | Manage `SalesInvoice`, `SalesInvoicePayments`, `CreditNote`, `Return` finance links, `view_financial_reports` | Cannot mutate physical `Inventory`, approve POs, or start `WorkOrder` runs |
| `Production Supervisor` | Production scheduling, MRP evaluation, shortage resolution | Full `WorkOrder` / `ProductionOrder` / `BOMItem` ops (`can_start_production`, `can_resolve_shortage`), `view_inventory` (`setup_roles` grants `can_adjust_stock` exclusively to `Plant Manager`) | Cannot edit `FinanceEntry` ledger postings or approve `ProcurementOrder` beyond maker-checker limits |
| `Plant Manager` | Oversight across all operational dashboards | Unfold Admin operational & approval authority (`view_workorder`, `view_productionorder`, `view_inventory`, `view_financeentry`, `can_resolve_shortage`, `can_approve_over_delivery`, `can_adjust_stock`, `view_financial_reports`) | Subject to maker-checker separation (`LR-12`) and immutable audit logging (`DR-10`) |

---

## 5. Maker-Checker Separation of Duties

### LR-12: Dual-Control on Money and Stock Mutations
- **Status:** `[PLANNED: Gate 3]` (Step 3.4)
- **Rule:** No single user account may both originate and approve high-risk financial commitments or direct stock adjustments:
  1. **Procurement Approval:** On `PurchaseOrder` and `ProcurementOrder` (Step 3.4 approval workflows), `clean()` and transition handlers must enforce `created_by != approved_by`, raising `ValidationError` / `PermissionDenied` if the creator attempts self-approval.
  2. **Manual Stock Adjustments:** On inventory adjustments (`can_adjust_stock`), the requesting operator (`created_by`) and the authorizing `Plant Manager` holding `core.can_adjust_stock` (`approved_by`) must be distinct authenticated users.
  3. **Audit Linkage:** Both `created_by` and `approved_by` must be persisted on the governing record and referenced in `ProcessExecutionLog` (`PEL-XXXXX`).
