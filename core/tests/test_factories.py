from decimal import Decimal
from django.test import TestCase

from core.models import Inventory
from core.tests.factories import (
    BillOfMaterialFactory,
    BOMFactory,
    BOMItemFactory,
    CustomerFactory,
    FinishedProductFactory,
    IntermediateProductFactory,
    InventoryFactory,
    ProductFactory,
    RawProductFactory,
    SalesInvoiceFactory,
    SupplierFactory,
    WorkOrderFactory,
)


class FactorySmokeTest(TestCase):
    def test_supplier_factory(self):
        supplier = SupplierFactory()
        self.assertIsNotNone(supplier.pk)
        self.assertTrue(supplier.supplier_code.startswith('SUP-'))

    def test_product_factories_and_traits(self):
        raw = RawProductFactory()
        inter = IntermediateProductFactory()
        finished = FinishedProductFactory()
        trait_raw = ProductFactory(raw=True)
        trait_inter = ProductFactory(intermediate=True)
        trait_finished = ProductFactory(finished=True)

        self.assertEqual(raw.product_type, 'RAW')
        self.assertIsNotNone(raw.supplier)
        self.assertIsNone(raw.selling_price)

        self.assertEqual(inter.product_type, 'INTERMEDIATE')
        self.assertIsNone(inter.supplier)
        self.assertIsInstance(inter.selling_price, Decimal)

        self.assertEqual(finished.product_type, 'FINISHED')
        self.assertIsNone(finished.supplier)
        self.assertIsInstance(finished.selling_price, Decimal)

        self.assertEqual(trait_raw.product_type, 'RAW')
        self.assertIsNone(trait_raw.selling_price)
        self.assertEqual(trait_inter.product_type, 'INTERMEDIATE')
        self.assertEqual(trait_finished.product_type, 'FINISHED')

    def test_inventory_factory_defaults_and_finished_upsert(self):
        raw_inv = InventoryFactory()
        self.assertEqual(raw_inv.location, 'Main Warehouse')
        self.assertIsInstance(raw_inv.quantity_available, Decimal)
        self.assertIsInstance(raw_inv.quantity_allocated, Decimal)
        self.assertIsInstance(raw_inv.unit_cost, Decimal)
        self.assertEqual(raw_inv.quantity_available, Decimal('100.00'))

        finished = FinishedProductFactory()
        fin_inv = InventoryFactory(product=finished, quantity_available=Decimal('42.50'))
        self.assertEqual(fin_inv.quantity_available, Decimal('42.50'))
        self.assertEqual(
            Inventory.objects.filter(product=finished, location='Main Warehouse').count(),
            1,
        )

    def test_bom_and_bom_item_factories(self):
        bom = BOMFactory()
        item = BOMItemFactory(bom=bom, quantity_required=Decimal('2.5000'))
        self.assertIsNotNone(bom.pk)
        self.assertIsNotNone(item.pk)
        self.assertEqual(item.quantity_required, Decimal('2.5000'))

        bom_with_items = BillOfMaterialFactory(items=2)
        self.assertEqual(bom_with_items.items.count(), 2)

    def test_customer_factory(self):
        customer = CustomerFactory()
        self.assertIsNotNone(customer.pk)
        self.assertTrue(customer.customer_name.startswith('Test Customer'))

    def test_work_order_factory(self):
        wo_plain = WorkOrderFactory()
        self.assertIsNotNone(wo_plain.pk)
        self.assertTrue(wo_plain.work_order_code.startswith('WOC-'))
        self.assertIsInstance(wo_plain.quantity_produced, Decimal)

        bom = BOMFactory(items=2)
        wo_bom = WorkOrderFactory(bill_of_material=bom)
        self.assertEqual(wo_bom.product, bom.product)
        self.assertEqual(wo_bom.material_lines.count(), 2)

    def test_sales_invoice_factory(self):
        inv_draft = SalesInvoiceFactory()
        self.assertIsNotNone(inv_draft.pk)
        self.assertTrue(inv_draft.invoice_number.startswith('SINV-'))
        self.assertEqual(inv_draft.total_amount, Decimal('1000.00'))

        inv_posted = SalesInvoiceFactory(status='POSTED', subtotal=Decimal('2500.00'))
        self.assertEqual(inv_posted.status, 'POSTED')
        self.assertEqual(inv_posted.total_amount, Decimal('2500.00'))
