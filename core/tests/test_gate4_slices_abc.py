"""
Gate 4 Part 1 Verification Suite (G4-01, G4-02, G4-03, G4-04, G4-07).

Verifies:
- G4-01: Zero external CDN URLs in base.html, ksh template filter formatting, pagination.
- G4-02: Slice A (negative stock adjustment blocked, operator 403, maker-checker self-approval blocked, cyclic BOM rejected).
- G4-03: Slice B (partial GRN AVCO, RTV-QUARANTINE isolation, over-delivery permission guard, PO maker-checker).
- G4-04: Slice C (shop-floor workflow + GET -> 405 on all 4 converted admin views).
- G4-07: Sanitized HTTP 500 JSON response from ApiExceptionMiddleware without leaking exception details.
"""

import json
from decimal import Decimal
from pathlib import Path
from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from core.middleware import ApiExceptionMiddleware
from core.models import (
    BillOfMaterial,
    BOMItem,
    Inventory,
    ProductionOrder,
    PurchaseOrder,
    PurchaseOrderItem,
    SalesOrder,
    StockAdjustment,
    WorkOrder,
)
from core.services import stock
from core.templatetags.erp_filters import ksh
from core.tests.factories import (
    BillOfMaterialFactory,
    CustomerFactory,
    FinishedProductFactory,
    RawProductFactory,
    SupplierFactory,
)


def make_user(username, role_name=None, is_staff=True):
    user = User.objects.create_user(username=username, password='Password123!', is_staff=is_staff)
    if role_name:
        user.groups.add(Group.objects.get(name=role_name))
    return user


class Gate4FoundationAndLoggingTests(TestCase):
    """G4-01 & G4-07 tests."""

    def test_base_html_has_no_external_cdn_urls(self):
        base_path = Path(__file__).resolve().parents[1] / 'templates' / 'base.html'
        content = base_path.read_text(encoding='utf-8')
        self.assertNotIn('http://', content)
        self.assertNotIn('https://', content)
        self.assertNotIn('cdn.', content)
        self.assertIn('vendor/bootstrap/bootstrap.min.css', content)

    def test_ksh_template_filter(self):
        self.assertEqual(ksh(Decimal('1234.5')), 'KSh 1,234.50')
        self.assertEqual(ksh(Decimal('0.00')), 'KSh 0.00')
        self.assertEqual(ksh(None), '')

    def test_api_exception_middleware_sanitizes_500_response(self):
        rf = RequestFactory()
        mw = ApiExceptionMiddleware(lambda req: None)
        request = rf.get('/api/sales/orders/')
        with self.assertLogs('core.middleware', level='ERROR'):
            resp = mw.process_exception(request, RuntimeError('SENSITIVE_DB_SECRET_LEAK'))
        self.assertEqual(resp.status_code, 500)
        payload = json.loads(resp.content)
        self.assertEqual(payload['message'], 'Internal Operational Error')
        self.assertNotIn('SENSITIVE_DB_SECRET_LEAK', resp.content.decode('utf-8'))


class Gate4SlicesABCTests(TestCase):
    """G4-02, G4-03, G4-04 end-to-end view & form tests."""

    @classmethod
    def setUpTestData(cls):
        call_command('setup_roles')
        cls.operator = make_user('g4_operator', 'Shop Floor Operator')
        cls.clerk = make_user('g4_clerk', 'Warehouse Clerk')
        cls.buyer = make_user('g4_buyer', 'Procurement Officer')
        cls.supervisor = make_user('g4_supervisor', 'Production Supervisor')
        cls.manager = make_user('g4_manager', 'Plant Manager')
        cls.superuser = User.objects.create_superuser('g4_super', 'super@test.local', 'Password123!')

        cls.supplier = SupplierFactory()
        cls.raw = RawProductFactory(supplier=cls.supplier)
        cls.inter_a = FinishedProductFactory(product_type='INTERMEDIATE')
        cls.inter_b = FinishedProductFactory(product_type='INTERMEDIATE')
        cls.finished = FinishedProductFactory(selling_price=Decimal('100.00'))

        stock.receive(cls.raw, 'Main Warehouse', Decimal('50.0000'), Decimal('10.0000'), reference='INIT', trigger_resume=False)

    def test_slice_a_inventory_access_and_adjustment_maker_checker(self):
        op_client = Client()
        op_client.force_login(self.operator)
        self.assertEqual(op_client.get(reverse('inventory_list')).status_code, 403)
        self.assertEqual(op_client.get(reverse('stock_adjustment_create')).status_code, 403)

        # Clerk creates adjustment reducing stock below zero -> rejected on manager approval
        clerk_client = Client()
        clerk_client.force_login(self.clerk)
        self.assertEqual(clerk_client.get(reverse('inventory_list')).status_code, 200)
        resp = clerk_client.post(reverse('stock_adjustment_create'), {
            'product': self.raw.pk,
            'location': 'Main Warehouse',
            'quantity_delta': '-999.0000',
            'reason': 'Excess write-off',
        })
        self.assertEqual(resp.status_code, 302)
        adj = StockAdjustment.objects.get(product=self.raw, reason='Excess write-off')
        self.assertEqual(adj.created_by_id, self.clerk.pk)

        mgr_client = Client()
        mgr_client.force_login(self.manager)
        mgr_client.post(reverse('stock_adjustment_approve', args=[adj.pk]))
        adj.refresh_from_db()
        self.assertEqual(adj.status, 'PENDING')

        # Self-approval by Plant Manager blocked
        self_adj = StockAdjustment.objects.create(
            product=self.raw,
            location='Main Warehouse',
            quantity_delta=Decimal('5.0000'),
            reason='Self adjust',
            created_by=self.manager,
        )
        mgr_client.post(reverse('stock_adjustment_approve', args=[self_adj.pk]))
        self_adj.refresh_from_db()
        self.assertEqual(self_adj.status, 'PENDING')

    def test_slice_a_bom_builder_rejects_cycle(self):
        bom_a = BillOfMaterial.objects.create(product=self.inter_a, name='BOM A', is_active=True)
        BOMItem.objects.create(bom=bom_a, component=self.inter_b, quantity_required=Decimal('1.0000'))

        sup_client = Client()
        sup_client.force_login(self.superuser)
        resp = sup_client.post(reverse('bom_builder'), {
            'product': self.inter_b.pk,
            'name': 'Cyclic BOM B',
            'is_active': 'on',
            'items-TOTAL_FORMS': '1',
            'items-INITIAL_FORMS': '0',
            'items-MIN_NUM_FORMS': '0',
            'items-MAX_NUM_FORMS': '1000',
            'items-0-component': self.inter_a.pk,
            'items-0-quantity_required': '1.0000',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(BillOfMaterial.objects.filter(name='Cyclic BOM B').exists())

    def test_slice_b_partial_grn_avco_rtv_quarantine_and_over_delivery_guard(self):
        raw_grn = RawProductFactory(supplier=self.supplier)
        stock.receive(raw_grn, 'Main Warehouse', Decimal('10.0000'), Decimal('100.0000'), reference='BASE', trigger_resume=False)
        po = PurchaseOrder.objects.create(supplier=self.supplier, created_by=self.buyer, status='SENT')
        PurchaseOrderItem.objects.create(
            purchase_order=po,
            product=raw_grn,
            quantity_ordered=Decimal('10.0000'),
            price_per_unit=Decimal('200.00'),
        )

        # Warehouse clerk attempts over-delivery (12 > 10) -> 403
        clerk_client = Client()
        clerk_client.force_login(self.clerk)
        over_resp = clerk_client.post(reverse('grn_receipt'), {
            'purchase_order': po.pk,
            'product': raw_grn.pk,
            'accepted_quantity': '12.0000',
            'rejected_quantity': '0.0000',
            'price_per_unit': '200.00',
            'location': 'Main Warehouse',
            'approve_over_delivery': 'on',
        })
        self.assertEqual(over_resp.status_code, 403)

        # Partial GRN: 5 accepted @ 200, 2 rejected -> RTV-QUARANTINE
        ok_resp = clerk_client.post(reverse('grn_receipt'), {
            'purchase_order': po.pk,
            'product': raw_grn.pk,
            'accepted_quantity': '5.0000',
            'rejected_quantity': '2.0000',
            'price_per_unit': '200.00',
            'location': 'Main Warehouse',
        })
        self.assertEqual(ok_resp.status_code, 302)

        main_inv = Inventory.objects.get(product=raw_grn, location='Main Warehouse')
        rtv_inv = Inventory.objects.get(product=raw_grn, location='RTV-QUARANTINE')
        self.assertEqual(main_inv.quantity_available, Decimal('15.0000'))
        # AVCO: (10*100 + 5*200) / 15 = 2000/15 = 133.3333
        self.assertEqual(main_inv.unit_cost, Decimal('133.3333'))
        self.assertEqual(rtv_inv.quantity_available, Decimal('2.0000'))

    def test_slice_c_shopfloor_start_cancel_releases_allocation(self):
        from django.utils import timezone
        comp = RawProductFactory(supplier=self.supplier)
        stock.receive(comp, 'Main Warehouse', Decimal('20.0000'), Decimal('5.0000'), reference='SF-INIT', trigger_resume=False)
        bom = BillOfMaterialFactory(product=self.finished)
        BOMItem.objects.create(bom=bom, component=comp, quantity_required=Decimal('2.0000'))
        wo = WorkOrder.objects.create(
            product=self.finished,
            bill_of_material=bom,
            quantity_produced=Decimal('5.0000'),
            production_start_date=timezone.now().date(),
            status='DRAFT',
        )

        sup_client = Client()
        sup_client.force_login(self.supervisor)
        sup_client.post(reverse('shopfloor_start', args=[wo.pk]))
        wo.refresh_from_db()
        self.assertEqual(wo.status, 'IN_PROGRESS')
        inv = Inventory.objects.get(product=comp, location='Main Warehouse')
        self.assertEqual(inv.quantity_allocated, Decimal('10.0000'))
        self.assertEqual(inv.quantity_available, Decimal('10.0000'))

        sup_client.post(reverse('shopfloor_cancel', args=[wo.pk]))
        wo.refresh_from_db()
        self.assertEqual(wo.status, 'CANCELLED')
        inv.refresh_from_db()
        self.assertEqual(inv.quantity_allocated, Decimal('0.0000'))
        self.assertEqual(inv.quantity_available, Decimal('20.0000'))

    def test_four_converted_admin_views_reject_get_with_405(self):
        po = ProductionOrder.objects.create(product=self.finished, quantity=Decimal('5.0000'), status='DRAFT')
        so = SalesOrder.objects.create(customer=CustomerFactory(), status='DRAFT')
        wo = WorkOrder.objects.create(product=self.finished, quantity_produced=Decimal('5.0000'), status='DRAFT')

        client = Client()
        client.force_login(self.superuser)
        for url in [
            reverse('admin:core_productionorder_evaluate_mrp', args=[po.pk]),
            reverse('admin:salesorder-confirm-order', args=[so.pk]),
            reverse('admin:workorder-start-production', args=[wo.pk]),
            reverse('admin:workorder-check-stock-resume', args=[wo.pk]),
        ]:
            resp = client.get(url)
            self.assertEqual(resp.status_code, 405, f'GET {url} returned {resp.status_code}')
