"""
Gate 3 Role-Based Access Control (RBAC) & Maker-Checker Test Suite (G3-01 to G3-05).

Covers:
1. G3-01 & G3-02: Idempotent setup_roles command provisioning the exact 7 canonical Group roles
   and all 4 custom Gate 3 permissions.
2. G3-03 & G3-05: RoleMatrixTest positive + negative allow/deny assertions across all 7 roles,
   HTTP 403 enforcement for operators and bare is_staff users on financial reports/exports,
   MRP shortage resolution routes, and sales/billing endpoints.
3. G3-04: Maker-checker separation of duties (created_by != approved_by) on PurchaseOrder,
   ProcurementOrder, StockAdjustment, and stock.adjust(...).
"""

import io
from decimal import Decimal
from django.contrib.auth.models import Group, Permission, User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse

from core.management.commands.setup_roles import ROLES
from core.models import (
    ProcessExecutionLog,
    ProcurementOrder,
    ProductionOrder,
    ProductionOrderItem,
    PurchaseOrder,
    StockAdjustment,
)
from core.services import stock
from core.tests.factories import (
    FinishedProductFactory,
    RawProductFactory,
    SalesInvoiceFactory,
    SupplierFactory,
)


def make_role_user(group_name, suffix='', is_staff=True):
    slug = group_name.replace(' ', '_').lower()
    username = f'{slug}_{suffix}' if suffix else slug
    user = User.objects.create_user(username=username, password='Password123!', is_staff=is_staff)
    user.groups.add(Group.objects.get(name=group_name))
    return user


class RoleMatrixTest(TestCase):
    """G3-01, G3-02, G3-03, G3-05: 7-role capability matrix and HTTP route enforcement."""

    @classmethod
    def setUpTestData(cls):
        out1 = io.StringIO()
        out2 = io.StringIO()
        call_command('setup_roles', stdout=out1)
        call_command('setup_roles', stdout=out2)
        cls.first_run_output = out1.getvalue()
        cls.second_run_output = out2.getvalue()

        cls.prod_order = ProductionOrder.objects.create(
            product=FinishedProductFactory(),
            quantity=Decimal('10.0000'),
            status='ON_HOLD_SHORTAGE',
        )
        cls.raw_material = RawProductFactory()
        cls.po_item = ProductionOrderItem.objects.create(
            production_order=cls.prod_order,
            raw_material=cls.raw_material,
            planned_quantity=Decimal('10.0000'),
            shortage_quantity=Decimal('5.0000'),
        )
        cls.invoice = SalesInvoiceFactory(
            status='POSTED',
            subtotal=Decimal('500.00'),
            tax_amount=Decimal('0.00'),
        )

    def test_setup_roles_is_idempotent_and_provisions_exact_7_canonical_groups(self):
        self.assertEqual(self.first_run_output, self.second_run_output)
        for role_name, expected_codenames in ROLES.items():
            grp = Group.objects.get(name=role_name)
            actual_codenames = set(grp.permissions.values_list('codename', flat=True))
            self.assertEqual(actual_codenames, set(expected_codenames), role_name)

        # Confirm all 4 Gate 3 custom permissions exist uniquely in core
        for codename in (
            'can_resolve_shortage',
            'view_financial_reports',
            'can_approve_over_delivery',
            'can_adjust_stock',
        ):
            self.assertEqual(
                Permission.objects.filter(content_type__app_label='core', codename=codename).count(),
                1,
                codename,
            )

    def test_only_supervisor_and_manager_hold_can_resolve_shortage(self):
        expected = [
            ('Shop Floor Operator', False),
            ('Warehouse Clerk', False),
            ('Procurement Officer', False),
            ('Sales Representative', False),
            ('Billing Officer', False),
            ('Production Supervisor', True),
            ('Plant Manager', True),
        ]
        for idx, (role, allowed) in enumerate(expected):
            user = make_role_user(role, f'res_{idx}')
            self.assertEqual(user.has_perm('core.can_resolve_shortage'), allowed, role)

    def test_only_billing_officer_and_plant_manager_hold_view_financial_reports(self):
        expected = [
            ('Shop Floor Operator', False),
            ('Warehouse Clerk', False),
            ('Procurement Officer', False),
            ('Sales Representative', False),
            ('Billing Officer', True),
            ('Production Supervisor', False),
            ('Plant Manager', True),
        ]
        for idx, (role, allowed) in enumerate(expected):
            user = make_role_user(role, f'fin_{idx}')
            self.assertEqual(user.has_perm('core.view_financial_reports'), allowed, role)

    def test_only_plant_manager_holds_can_adjust_stock_and_approve_over_delivery(self):
        for idx, role in enumerate(ROLES.keys()):
            user = make_role_user(role, f'mgr_{idx}')
            is_manager = role == 'Plant Manager'
            self.assertEqual(user.has_perm('core.can_adjust_stock'), is_manager, role)
            self.assertEqual(user.has_perm('core.can_approve_over_delivery'), is_manager, role)

    def test_financial_report_and_export_routes_enforce_view_financial_reports(self):
        report_urls = [
            reverse('reports_dashboard'),
            reverse('admin_reports_dashboard'),
            reverse('export_financial_analytics_excel'),
            reverse('export_shopfloor_analytics_excel'),
        ]

        # Denied roles (including Shop Floor Operator with is_staff=True and bare staff user)
        for idx, role in enumerate([
            'Shop Floor Operator',
            'Warehouse Clerk',
            'Procurement Officer',
            'Sales Representative',
            'Production Supervisor',
        ]):
            user = make_role_user(role, f'rep_deny_{idx}', is_staff=True)
            client = Client()
            client.force_login(user)
            for url in report_urls:
                resp = client.get(url)
                self.assertEqual(resp.status_code, 403, f'{role} on {url} returned {resp.status_code}')

        bare_staff = User.objects.create_user(username='bare_staff_rep', password='pw', is_staff=True)
        bare_client = Client()
        bare_client.force_login(bare_staff)
        for url in report_urls:
            self.assertEqual(bare_client.get(url).status_code, 403)

        # Allowed roles: Billing Officer & Plant Manager
        for idx, role in enumerate(['Billing Officer', 'Plant Manager']):
            user = make_role_user(role, f'rep_ok_{idx}', is_staff=True)
            client = Client()
            client.force_login(user)
            for url in report_urls:
                resp = client.get(url)
                self.assertEqual(resp.status_code, 200, f'{role} on {url} returned {resp.status_code}')

    def test_resolve_routes_enforce_can_resolve_shortage_across_roles(self):
        resolve_urls = [
            reverse('mrp_resolve_action'),
            reverse('admin:core_productionorder_resolve_downscale', args=[self.prod_order.pk, self.po_item.pk]),
            reverse('admin:core_productionorder_resolve_override', args=[self.prod_order.pk, self.po_item.pk]),
        ]
        payload = {
            'production_order_id': self.prod_order.pk,
            'component_id': self.raw_material.pk,
            'shortfall_qty': '5.00',
            'resolution_action': 'raw_hold_inbound',
        }

        # Shop Floor Operator and Procurement Officer (even with change_productionorder absent) -> 403
        for idx, role in enumerate(['Shop Floor Operator', 'Warehouse Clerk', 'Procurement Officer', 'Billing Officer']):
            user = make_role_user(role, f'mrp_deny_{idx}', is_staff=True)
            client = Client()
            client.force_login(user)
            for url in resolve_urls:
                resp = client.post(url, data=payload)
                self.assertEqual(resp.status_code, 403, f'{role} POST {url} returned {resp.status_code}')

        # User with change_productionorder ONLY (without can_resolve_shortage) must ALSO receive 403
        change_only = User.objects.create_user(username='change_po_only', password='pw', is_staff=True)
        change_only.user_permissions.add(
            Permission.objects.get(content_type__app_label='core', codename='change_productionorder')
        )
        c_only = Client()
        c_only.force_login(change_only)
        for url in resolve_urls:
            self.assertEqual(c_only.post(url, data=payload).status_code, 403)

    def test_bare_is_staff_user_denied_on_sales_billing_drf_get_and_post(self):
        bare_staff = User.objects.create_user(username='bare_staff_api', password='pw', is_staff=True)
        client = Client()
        client.force_login(bare_staff)

        self.assertEqual(client.get('/api/sales/orders/').status_code, 403)
        self.assertEqual(client.get('/api/sales/invoices/').status_code, 403)
        self.assertEqual(client.get('/api/sales/credit-notes/').status_code, 403)

        # Sales Representative can read/create orders, but cannot record invoice payments
        sales_rep = make_role_user('Sales Representative', 'api_check')
        sales_client = Client()
        sales_client.force_login(sales_rep)
        self.assertEqual(sales_client.get('/api/sales/orders/').status_code, 200)
        pay_resp = sales_client.post(
            f'/api/sales/invoices/{self.invoice.pk}/record-payment/',
            data='{"amount": "50.00", "payment_method": "CASH"}',
            content_type='application/json',
        )
        self.assertEqual(pay_resp.status_code, 403)


class MakerCheckerSeparationTests(TestCase):
    """G3-04 / LR-12: Dual-control enforcement on PurchaseOrder, ProcurementOrder, and StockAdjustment."""

    @classmethod
    def setUpTestData(cls):
        call_command('setup_roles')
        cls.supplier = SupplierFactory()
        cls.raw_product = RawProductFactory(supplier=cls.supplier)

    def test_purchase_order_rejects_self_approval_in_clean_save_and_approve(self):
        proc_officer = make_role_user('Procurement Officer', 'po_maker')
        manager = make_role_user('Plant Manager', 'po_checker')

        po = PurchaseOrder.objects.create(supplier=self.supplier, created_by=proc_officer)

        with self.assertRaises(ValidationError):
            po.approve(proc_officer)

        po.approved_by = proc_officer
        with self.assertRaises(ValidationError):
            po.clean()
        with self.assertRaises(ValidationError):
            po.save()

        po.refresh_from_db()
        self.assertIsNone(po.approved_by_id)

        # Distinct Plant Manager approves cleanly
        po.approve(manager)
        po.refresh_from_db()
        self.assertEqual(po.approved_by_id, manager.pk)
        self.assertEqual(po.status, 'SENT')

    def test_procurement_order_over_delivery_enforces_permission_and_distinct_approver(self):
        clerk = make_role_user('Warehouse Clerk', 'grn_clerk')
        manager_a = make_role_user('Plant Manager', 'mgr_a')
        manager_b = make_role_user('Plant Manager', 'mgr_b')

        proc = ProcurementOrder.objects.create(
            product=self.raw_product,
            quantity=Decimal('25.0000'),
            price_per_unit=Decimal('10.00'),
            status='PENDING',
            created_by=manager_a,
        )

        # Warehouse Clerk lacks can_approve_over_delivery -> PermissionDenied
        with self.assertRaises(PermissionDenied):
            proc.approve_over_delivery(clerk)

        # Creator Plant Manager cannot self-approve -> ValidationError
        with self.assertRaises(ValidationError):
            proc.approve_over_delivery(manager_a)

        proc.approved_by = manager_a
        with self.assertRaises(ValidationError):
            proc.save()

        # Second Plant Manager approves cleanly and persists PEL audit entry
        proc.refresh_from_db()
        proc.approve_over_delivery(manager_b, notes='Accepted +5% supplier tolerance')
        proc.refresh_from_db()
        self.assertEqual(proc.approved_by_id, manager_b.pk)
        self.assertTrue(
            ProcessExecutionLog.objects.filter(
                process_type='OVER_DELIVERY_APPROVAL',
                logged_by=manager_b,
            ).exists()
        )

    def test_stock_adjustment_enforces_permission_maker_checker_and_stock_service_guard(self):
        clerk = make_role_user('Warehouse Clerk', 'adj_clerk')
        operator = make_role_user('Shop Floor Operator', 'adj_op')
        manager_creator = make_role_user('Plant Manager', 'adj_mgr_creator')
        manager_approver = make_role_user('Plant Manager', 'adj_mgr_approver')

        stock.receive(
            self.raw_product,
            'Main Warehouse',
            Decimal('100.0000'),
            Decimal('20.0000'),
            reference='INIT-ADJ-STOCK',
            trigger_resume=False,
        )

        # 1. Operator / Clerk cannot approve stock adjustments -> PermissionDenied
        adj = StockAdjustment.objects.create(
            product=self.raw_product,
            location='Main Warehouse',
            quantity_delta=Decimal('-5.0000'),
            reason='Damaged bag write-off',
            created_by=clerk,
        )
        with self.assertRaises(PermissionDenied):
            adj.approve(operator)
        with self.assertRaises(PermissionDenied):
            adj.approve(clerk)

        # 2. Plant Manager who created an adjustment cannot self-approve -> ValidationError
        mgr_adj = StockAdjustment.objects.create(
            product=self.raw_product,
            location='Main Warehouse',
            quantity_delta=Decimal('10.0000'),
            reason='Cycle count surplus',
            created_by=manager_creator,
        )
        with self.assertRaises(ValidationError):
            mgr_adj.approve(manager_creator)

        mgr_adj.approved_by = manager_creator
        with self.assertRaises(ValidationError):
            mgr_adj.save()

        # Direct stock.adjust call also enforces permission & maker-checker
        with self.assertRaises(PermissionDenied):
            stock.adjust(
                self.raw_product,
                'Main Warehouse',
                Decimal('1.0000'),
                created_by=clerk,
                approved_by=clerk,
            )
        with self.assertRaises(ValidationError):
            stock.adjust(
                self.raw_product,
                'Main Warehouse',
                Decimal('1.0000'),
                created_by=manager_creator,
                approved_by=manager_creator,
            )

        # 3. Distinct Plant Manager approves clerk's adjustment -> updates stock & logs PEL
        adj.approve(manager_approver)
        adj.refresh_from_db()
        self.assertEqual(adj.status, 'APPROVED')
        self.assertEqual(adj.approved_by_id, manager_approver.pk)

        inv = self.raw_product.stock.get(location='Main Warehouse')
        self.assertEqual(inv.quantity_available, Decimal('95.0000'))
        self.assertTrue(
            ProcessExecutionLog.objects.filter(
                process_type='STOCK_ADJUSTMENT',
                logged_by=manager_approver,
            ).exists()
        )
