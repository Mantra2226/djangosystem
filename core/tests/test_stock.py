"""Stock and inventory invariant tests (Gate 1, Step 1.4)."""

from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import TestCase

from core.models import Inventory, ProcurementOrder, ProductionOrder
from core.tests.factories import (
    BillOfMaterialFactory,
    BOMItemFactory,
    FinishedProductFactory,
    IntermediateProductFactory,
    InventoryFactory,
    RawProductFactory,
)


class FIN02NegativeStockPreventionTest(TestCase):
    """FIN-02: Overdrawing stock must raise InsufficientStock and raw negative updates must raise IntegrityError."""

    def test_deducting_more_than_available_raises_insufficient_stock(self):
        try:
            from core.services.stock import InsufficientStock, deduct
        except ModuleNotFoundError:
            self.fail("FIN-02: core.services.stock.deduct / InsufficientStock not yet implemented (Gate 2 Step 2.1)")

        inv = InventoryFactory(quantity_available=Decimal('10.00'))
        with self.assertRaises(InsufficientStock):
            deduct(inv.product, inv.location, Decimal('15.00'), reference='TEST-OVERDRAW')

    def test_raw_negative_inventory_update_raises_integrity_error(self):
        inv = InventoryFactory(quantity_available=Decimal('10.00'))
        with self.assertRaises(IntegrityError):
            Inventory.objects.filter(pk=inv.pk).update(quantity_available=Decimal('-1.00'))


class FIN05AVCOSupplierCancellationTest(TestCase):
    """FIN-05: Cancelling a delivery after partial consumption must leave unit_cost non-negative and unchanged."""

    def test_cancelling_delivery_after_partial_consumption_preserves_unit_cost(self):
        raw = RawProductFactory()
        inv = InventoryFactory(
            product=raw,
            location='Main Warehouse',
            quantity_available=Decimal('10.00'),
            unit_cost=Decimal('100.00'),
        )
        po = ProcurementOrder.objects.create(
            product=raw,
            quantity=Decimal('10.00'),
            price_per_unit=Decimal('200.00'),
            status='DELIVERED',
            delivery_location='Main Warehouse',
        )
        inv.refresh_from_db()
        self.assertEqual(inv.unit_cost, Decimal('150.00'))
        self.assertEqual(inv.quantity_available, Decimal('20.00'))

        # Simulate partial consumption reducing stock below the delivered batch quantity
        Inventory.objects.filter(pk=inv.pk).update(quantity_available=Decimal('12.00'))

        po.status = 'CANCELLED'
        po.save()

        inv.refresh_from_db()
        self.assertGreaterEqual(inv.unit_cost, Decimal('0.00'))
        self.assertEqual(inv.unit_cost, Decimal('150.00'))


class CON02InventorySignalStormTest(TestCase):
    """CON-02: Saving an Inventory row with an ON_HOLD_SHORTAGE order must trigger zero recursive MRP evaluations."""

    def test_saving_inventory_triggers_no_recursive_mrp_evaluation(self):
        raw = RawProductFactory()
        inv = InventoryFactory(product=raw, quantity_available=Decimal('10.00'))
        ProductionOrder.objects.create(
            product=FinishedProductFactory(),
            quantity=Decimal('5.00'),
            status='ON_HOLD_SHORTAGE',
        )

        with patch('core.signals.check_and_auto_resume_on_hold_orders') as mock_resume:
            inv.quantity_available = Decimal('15.00')
            inv.save(update_fields=['quantity_available'])

        self.assertEqual(mock_resume.call_count, 0)


class ARCH02CircularBOMDetectionTest(TestCase):
    """ARCH-02: A 3-node indirect circular BOM (A -> B -> C -> A) must raise ValidationError."""

    def test_three_node_bom_cycle_raises_validation_error(self):
        prod_a = IntermediateProductFactory()
        prod_b = IntermediateProductFactory()
        prod_c = IntermediateProductFactory()

        bom_a = BillOfMaterialFactory(product=prod_a)
        bom_b = BillOfMaterialFactory(product=prod_b)
        bom_c = BillOfMaterialFactory(product=prod_c)

        BOMItemFactory(bom=bom_a, component=prod_b, quantity_required=Decimal('1.0000'))
        BOMItemFactory(bom=bom_b, component=prod_c, quantity_required=Decimal('1.0000'))

        with self.assertRaises(ValidationError):
            BOMItemFactory(bom=bom_c, component=prod_a, quantity_required=Decimal('1.0000'))
