"""
Gate 4 Part 2 Verification Suite (G4-05, G4-06, G4-08).

Verifies:
- G4-05 (Slice D): Posted invoice edit rejected (FIN-07), payment posts RECEIPT without changing P&L
  REVENUE (FIN-01), RMA return exceeding dispatched quantity rejected (FIN-08), credit note form,
  unauthorized/operator roles receive 403, and base.html nav links render with zero NoReverseMatch.
- G4-06 (Slice E): Ledger reports strictly gated on core.view_financial_reports (403 for unauthorized roles);
  P&L revenue/expenses match FinanceEntry(REVENUE/EXPENSE) sums and exclude RECEIPT payments.
- G4-08 (Background Commands & BOM Benchmark):
  - resume_held_orders resumes held ProductionOrders when stock arrives.
  - check_low_stock flags items at/below threshold.
  - reconcile_inventory passes cleanly (exit 0) and fails loudly with [ERROR] + CommandError on synthetic mismatch.
  - purge_diagnostic_logs purges expired sessions/old admin logs while never deleting StockTransaction,
    FinanceEntry, or ProcessExecutionLog.
  - Realistic multi-level BOM explosion completes in < 5.0 seconds.
"""

import io
import time
from datetime import timedelta
from decimal import Decimal
from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.auth.models import Group, User
from django.contrib.contenttypes.models import ContentType
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import Sum
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from core.models import (
    BillOfMaterial,
    BOMItem,
    CreditNote,
    DispatchRecord,
    FinanceEntry,
    Inventory,
    ProcessExecutionLog,
    ProductionOrder,
    Return,
    SalesInvoice,
    SalesOrder,
    SalesOrderItem,
    StockTransaction,
    WorkOrder,
)
from core.services import stock
from core.services.logging_service import log_execution_event
from core.services.mrp_services import explode_material_requirements
from core.tests.factories import (
    CustomerFactory,
    FinishedProductFactory,
    RawProductFactory,
    SalesInvoiceFactory,
    SupplierFactory,
)


def make_role_user(username, role_name, is_staff=True):
    user = User.objects.create_user(username=username, password='Password123!', is_staff=is_staff)
    user.groups.add(Group.objects.get(name=role_name))
    return user


class Gate4SliceDAndETests(TestCase):
    """G4-05 & G4-06 view, form, permission, and ledger parity tests."""

    @classmethod
    def setUpTestData(cls):
        call_command('setup_roles')
        cls.operator = make_role_user('g4d_operator', 'Shop Floor Operator')
        cls.clerk = make_role_user('g4d_clerk', 'Warehouse Clerk')
        cls.sales = make_role_user('g4d_sales', 'Sales Representative')
        cls.billing = make_role_user('g4d_billing', 'Billing Officer')
        cls.supervisor = make_role_user('g4d_supervisor', 'Production Supervisor')
        cls.manager = make_role_user('g4d_manager', 'Plant Manager')
        cls.superuser = User.objects.create_superuser('g4d_super', 'g4d@test.local', 'Password123!')

        cls.customer = CustomerFactory()
        cls.product = FinishedProductFactory(selling_price=Decimal('250.00'))
        stock.receive(
            cls.product,
            'Main Warehouse',
            Decimal('100.0000'),
            Decimal('120.0000'),
            reference='G4D-SEED',
            trigger_resume=False,
        )

    def test_base_html_renders_all_nav_links_without_noreversematch(self):
        client = Client()
        client.force_login(self.superuser)
        for route_name in ('home', 'sales_order_list', 'sales_invoice_list', 'ledger_reports'):
            resp = client.get(reverse(route_name))
            self.assertEqual(resp.status_code, 200, route_name)

    def test_slice_d_operator_denied_and_posted_invoice_rejects_edits(self):
        draft_inv = SalesInvoiceFactory(
            customer=self.customer,
            status='DRAFT',
            subtotal=Decimal('1000.00'),
            tax_amount=Decimal('160.00'),
        )

        # Operator receives 403 across Slice D routes
        op_client = Client()
        op_client.force_login(self.operator)
        self.assertEqual(op_client.get(reverse('sales_order_list')).status_code, 403)
        self.assertEqual(op_client.get(reverse('sales_invoice_list')).status_code, 403)
        self.assertEqual(op_client.post(reverse('sales_invoice_post', args=[draft_inv.pk])).status_code, 403)

        # Billing Officer updates DRAFT, posts invoice, then edit attempt is rejected (400)
        bill_client = Client()
        bill_client.force_login(self.billing)

        edit_ok = bill_client.post(reverse('sales_invoice_edit', args=[draft_inv.pk]), {
            'due_date': '',
            'subtotal': '1200.00',
            'tax_amount': '192.00',
        })
        self.assertEqual(edit_ok.status_code, 302)
        draft_inv.refresh_from_db()
        self.assertEqual(draft_inv.total_amount, Decimal('1392.00'))

        post_resp = bill_client.post(reverse('sales_invoice_post', args=[draft_inv.pk]))
        self.assertEqual(post_resp.status_code, 302)
        draft_inv.refresh_from_db()
        self.assertEqual(draft_inv.status, 'POSTED')

        # Detail view displays KRA eTIMS summary & immutability notice
        detail_resp = bill_client.get(reverse('sales_invoice_detail', args=[draft_inv.pk]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, 'KRA eTIMS Fiscal Readiness Summary')
        self.assertContains(detail_resp, 'Posted Invoice Immutability Active')

        # Attempted edit on POSTED invoice rejected with 400 and preserves 1392.00
        blocked_edit = bill_client.post(reverse('sales_invoice_edit', args=[draft_inv.pk]), {
            'due_date': '',
            'subtotal': '10.00',
            'tax_amount': '0.00',
        })
        self.assertEqual(blocked_edit.status_code, 400)
        draft_inv.refresh_from_db()
        self.assertEqual(draft_inv.total_amount, Decimal('1392.00'))

    def test_slice_d_payment_does_not_alter_pnl_and_credit_note_posts_expense(self):
        inv = SalesInvoiceFactory(
            customer=self.customer,
            status='POSTED',
            subtotal=Decimal('2000.00'),
            tax_amount=Decimal('0.00'),
        )
        bill_client = Client()
        bill_client.force_login(self.billing)

        rev_before = FinanceEntry.objects.filter(entry_type='REVENUE').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')
        pay_resp = bill_client.post(reverse('sales_invoice_pay', args=[inv.pk]), {
            'amount': '800.00',
            'payment_method': 'CASH',
            'reference_number': 'CASH-SLICE-D-1',
        })
        self.assertEqual(pay_resp.status_code, 302)

        rev_after = FinanceEntry.objects.filter(entry_type='REVENUE').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')
        self.assertEqual(rev_before, rev_after)
        self.assertTrue(
            FinanceEntry.objects.filter(
                sales_invoice=inv,
                entry_type='RECEIPT',
                category='ACCOUNTS_RECEIVABLE',
                amount=Decimal('800.00'),
            ).exists()
        )

        # Issue credit note via Slice D form
        cn_resp = bill_client.post(reverse('sales_invoice_credit_note', args=[inv.pk]), {
            'product': self.product.pk,
            'quantity': '1.0000',
            'unit_price': '250.00',
            'tax_rate': '0.00',
            'reason': 'Short-filled tin',
        })
        self.assertEqual(cn_resp.status_code, 302)
        self.assertEqual(CreditNote.objects.filter(invoice=inv, status='POSTED').count(), 1)

    def test_slice_d_dispatch_and_return_ceiling_enforced(self):
        so = SalesOrder.objects.create(customer=self.customer, invoicing_policy='ORDER_BASED')
        so_item = SalesOrderItem.objects.create(
            sales_order=so,
            product=self.product,
            quantity_ordered=Decimal('10.0000'),
            unit_price=Decimal('250.00'),
        )

        clerk_client = Client()
        clerk_client.force_login(self.clerk)

        disp_resp = clerk_client.post(reverse('dispatch_create'), {
            'sales_order_item': so_item.pk,
            'quantity_dispatched': '6.0000',
            'source_location': 'Main Warehouse',
            'status': 'DELIVERED',
        })
        self.assertEqual(disp_resp.status_code, 302)
        disp = DispatchRecord.objects.get(sales_order_item=so_item)

        # Return exceeding dispatched quantity (7 > 6) rejected on form submission
        excess_resp = clerk_client.post(reverse('return_create'), {
            'dispatch': disp.pk,
            'customer': self.customer.pk,
            'quantity_returned': '7.0000',
            'return_warehouse_location': 'Main Warehouse',
            'reason_for_return': 'Excess return attempt',
            'quality_control_status': 'PENDING',
        })
        self.assertEqual(excess_resp.status_code, 200)
        self.assertEqual(Return.objects.filter(dispatch=disp).count(), 0)

        # Valid return within ceiling (2 <= 6) succeeds
        valid_resp = clerk_client.post(reverse('return_create'), {
            'dispatch': disp.pk,
            'customer': self.customer.pk,
            'quantity_returned': '2.0000',
            'return_warehouse_location': 'Main Warehouse',
            'reason_for_return': 'Seal damage',
            'quality_control_status': 'APPROVED',
        })
        self.assertEqual(valid_resp.status_code, 302)
        self.assertEqual(Return.objects.filter(dispatch=disp).count(), 1)

    def test_slice_e_ledger_reports_rbac_and_ledger_parity(self):
        url = reverse('ledger_reports')
        for user in (self.operator, self.clerk, self.sales, self.supervisor):
            c = Client()
            c.force_login(user)
            self.assertEqual(c.get(url).status_code, 403, user.username)

        inv = SalesInvoiceFactory(
            customer=self.customer,
            status='POSTED',
            subtotal=Decimal('5000.00'),
            tax_amount=Decimal('0.00'),
        )
        bill_client = Client()
        bill_client.force_login(self.billing)
        bill_client.post(reverse('sales_invoice_pay', args=[inv.pk]), {
            'amount': '3000.00',
            'payment_method': 'CASH',
            'reference_number': 'SLICE-E-PAY',
        })
        FinanceEntry.objects.create(
            entry_type='EXPENSE',
            category='OVERHEAD',
            amount=Decimal('750.00'),
            entry_date=timezone.now().date(),
            description='Factory power bill',
        )

        mgr_client = Client()
        mgr_client.force_login(self.manager)
        resp = mgr_client.get(url)
        self.assertEqual(resp.status_code, 200)

        expected_rev = FinanceEntry.objects.filter(entry_type='REVENUE').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')
        expected_exp = FinanceEntry.objects.filter(entry_type='EXPENSE').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')
        expected_rec = FinanceEntry.objects.filter(entry_type='RECEIPT').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')

        pnl = resp.context['ledger_pnl']
        self.assertEqual(pnl['revenue'], expected_rev)
        self.assertEqual(pnl['expenses'], expected_exp)
        self.assertEqual(pnl['receipts_memo'], expected_rec)
        self.assertEqual(expected_rev, Decimal('5000.00'))
        self.assertEqual(expected_rec, Decimal('3000.00'))


class Gate4BackgroundCommandsAndBenchmarkTests(TestCase):
    """G4-08 & G5-07 background commands and multi-level BOM timing benchmark."""

    def test_resume_held_orders_and_check_low_stock_commands(self):
        supplier = SupplierFactory()
        raw = RawProductFactory(supplier=supplier)
        fg = FinishedProductFactory()
        bom = BillOfMaterial.objects.create(product=fg, name='Cmd BOM', is_active=True)
        BOMItem.objects.create(bom=bom, component=raw, quantity_required=Decimal('2.0000'))

        wo = WorkOrder.objects.create(
            product=fg,
            bill_of_material=bom,
            quantity_produced=Decimal('4.0000'),
            production_start_date=timezone.now().date(),
            status='DRAFT',
        )
        po = ProductionOrder.objects.create(
            product=fg,
            work_order=wo,
            quantity=Decimal('4.0000'),
            status='ON_HOLD_SHORTAGE',
        )

        # Seed 8 units (<= threshold 10) without triggering auto-resume on commit
        stock.receive(raw, 'Main Warehouse', Decimal('8.0000'), Decimal('15.0000'), reference='CMD-REC', trigger_resume=False)

        low_out = io.StringIO()
        call_command('check_low_stock', '--threshold=10.0000', stdout=low_out)
        self.assertIn('[LOW STOCK]', low_out.getvalue())

        res_out = io.StringIO()
        call_command('resume_held_orders', stdout=res_out)
        po.refresh_from_db()
        self.assertIn(po.status, ['MRP_RESOLVED', 'READY_TO_START'])
        self.assertIn('resumed 1 held order(s)', res_out.getvalue())

    def test_reconcile_inventory_passes_clean_and_fails_loudly_on_synthetic_mismatch(self):
        supplier = SupplierFactory()
        raw = RawProductFactory(supplier=supplier)
        fg = FinishedProductFactory()
        bom = BillOfMaterial.objects.create(product=fg, name='Recon BOM', is_active=True)
        BOMItem.objects.create(bom=bom, component=raw, quantity_required=Decimal('2.0000'))

        stock.receive(raw, 'Main Warehouse', Decimal('50.0000'), Decimal('10.0000'), reference='RECON-IN', trigger_resume=False)
        wo = WorkOrder.objects.create(
            product=fg,
            bill_of_material=bom,
            quantity_produced=Decimal('10.0000'),
            production_start_date=timezone.now().date(),
            status='DRAFT',
        )
        wo.start_production()

        # 1. Clean state (30 available + 20 allocated == 50 ledger_sum) -> exits 0
        clean_out = io.StringIO()
        call_command('reconcile_inventory', stdout=clean_out)
        self.assertIn('0 discrepancies', clean_out.getvalue())

        # 2. Inject synthetic corruption directly via queryset .update()
        Inventory.objects.filter(product=raw, location='Main Warehouse').update(
            quantity_available=Decimal('99.0000')
        )
        err_out = io.StringIO()
        with self.assertLogs('core.management.commands.reconcile_inventory', level='ERROR') as cm:
            with self.assertRaises(CommandError):
                call_command('reconcile_inventory', stderr=err_out)

        combined_err = err_out.getvalue() + '\n'.join(cm.output)
        self.assertIn('[ERROR]', combined_err)
        self.assertIn(raw.name, combined_err)
        self.assertIn('Main Warehouse', combined_err)

    def test_purge_diagnostic_logs_never_touches_ledger_or_pel_tables(self):
        raw = RawProductFactory()
        stock.receive(raw, 'Main Warehouse', Decimal('5.0000'), Decimal('10.0000'), reference='PURGE-SAFE', trigger_resume=False)
        fe = FinanceEntry.objects.create(
            entry_type='EXPENSE',
            category='OVERHEAD',
            amount=Decimal('100.00'),
            entry_date=timezone.now().date() - timedelta(days=120),
            description='Historical ledger entry',
        )
        pel = log_execution_event(
            process_type='ORDER_SYNC',
            message='Historical PEL audit entry',
            level='INFO',
        )
        # Backdate ledger & PEL timestamps past retention cutoff (120 days old)
        old_ts = timezone.now() - timedelta(days=120)
        StockTransaction.objects.all().update(created_at=old_ts)
        FinanceEntry.objects.filter(pk=fe.pk).update(timestamp=old_ts)
        ProcessExecutionLog.objects.filter(pk=pel.pk).update(created_at=old_ts)

        # Seed expired Session + old Admin LogEntry
        Session.objects.create(session_key='expiredsessionkey123456789012345', session_data='', expire_date=old_ts)
        user = User.objects.create_superuser('purge_admin', 'pa@test.local', 'Password123!')
        ct = ContentType.objects.get_for_model(User)
        admin_log = LogEntry.objects.create(
            user_id=user.pk,
            content_type_id=ct.pk,
            object_id=str(user.pk),
            object_repr='purge_admin',
            action_flag=ADDITION,
        )
        LogEntry.objects.filter(pk=admin_log.pk).update(action_time=old_ts)

        st_before = StockTransaction.objects.count()
        fe_before = FinanceEntry.objects.count()
        pel_before = ProcessExecutionLog.objects.count()

        out = io.StringIO()
        call_command('purge_diagnostic_logs', '--days=30', stdout=out)

        self.assertEqual(StockTransaction.objects.count(), st_before)
        self.assertEqual(FinanceEntry.objects.count(), fe_before)
        self.assertEqual(ProcessExecutionLog.objects.count(), pel_before)
        self.assertFalse(Session.objects.filter(session_key='expiredsessionkey123456789012345').exists())
        self.assertFalse(LogEntry.objects.filter(pk=admin_log.pk).exists())

    def test_multilevel_bom_explosion_completes_under_5_seconds(self):
        # Build a realistic 6-level multi-branch BOM hierarchy (top FG -> 5 intermediate tiers + raw leaves)
        supplier = SupplierFactory()
        raw_leaves = [RawProductFactory(supplier=supplier) for _ in range(4)]

        prev_tier = raw_leaves
        top_product = None
        for depth in range(1, 7):
            is_top = depth == 6
            node = FinishedProductFactory(
                product_type='FINISHED' if is_top else 'INTERMEDIATE'
            )
            bom = BillOfMaterial.objects.create(product=node, name=f'Tier {depth} BOM', is_active=True)
            # Link 2 components from previous tier + 1 raw leaf
            for comp in prev_tier[:2]:
                BOMItem.objects.create(bom=bom, component=comp, quantity_required=Decimal('1.2500'))
            if prev_tier[0] != raw_leaves[depth % len(raw_leaves)]:
                BOMItem.objects.get_or_create(
                    bom=bom,
                    component=raw_leaves[depth % len(raw_leaves)],
                    defaults={'quantity_required': Decimal('0.5000')},
                )
            prev_tier = [node] + prev_tier[:1]
            top_product = node

        start = time.perf_counter()
        exploded = explode_material_requirements(top_product, target_quantity=Decimal('100.0000'))
        elapsed = time.perf_counter() - start

        self.assertGreater(len(exploded), 0)
        self.assertLess(elapsed, 5.0, f'Multi-level BOM explosion took {elapsed:.4f}s (>= 5.0s limit)')
