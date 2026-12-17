"""Characterization tests for manufacturing workflows (Gate 1, Step 1.3)."""

from decimal import Decimal
from django.db.models import Sum
from django.test import TestCase

from core.models import ProductionOrder, StockTransaction
from core.tests.factories import (
    BillOfMaterialFactory,
    FinishedProductFactory,
    InventoryFactory,
    RawProductFactory,
    WorkOrderFactory,
)


class WOC0041CharacterizationTest(TestCase):
    """Characterization test freezing WOC-0041 3-phase inventory lifecycle behavior."""

    def test_woc0041_three_phase_allocation_incremental_consumption_and_completion(self):
        # Setup: 2-component BOM and seeded inventory using Decimal values only
        raw_cc = RawProductFactory(name='Calcium Carbonate Powder')
        raw_oil = RawProductFactory(name='Raw Linseed Oil')
        finished_putty = FinishedProductFactory(name='Glass Putty 1kg Tin')

        bom = BillOfMaterialFactory(
            product=finished_putty,
            items=[
                (raw_cc, Decimal('0.8000')),
                (raw_oil, Decimal('0.2000')),
            ],
        )

        cc_inv = InventoryFactory(
            product=raw_cc,
            location='Main Warehouse',
            quantity_available=Decimal('200.00'),
            quantity_allocated=Decimal('0.0000'),
            unit_cost=Decimal('25.00'),
        )
        oil_inv = InventoryFactory(
            product=raw_oil,
            location='Main Warehouse',
            quantity_available=Decimal('100.00'),
            quantity_allocated=Decimal('0.0000'),
            unit_cost=Decimal('80.00'),
        )
        putty_inv = InventoryFactory(
            product=finished_putty,
            location='Main Warehouse',
            quantity_available=Decimal('0.00'),
            quantity_allocated=Decimal('0.0000'),
            unit_cost=Decimal('0.00'),
        )

        wo = WorkOrderFactory(
            product=finished_putty,
            bill_of_material=bom,
            quantity_produced=Decimal('100.00'),
            status='DRAFT',
        )
        ProductionOrder.objects.create(
            product=finished_putty,
            work_order=wo,
            quantity=Decimal('100.00'),
            status='READY_TO_START',
        )

        # Phase 1: Start production -> reserves BOM requirements
        success, msg = wo.start_production()
        self.assertTrue(success, msg)
        wo.refresh_from_db()
        self.assertEqual(wo.status, 'IN_PROGRESS')
        self.assertTrue(wo.is_inventory_allocated)

        cc_inv.refresh_from_db()
        oil_inv.refresh_from_db()
        putty_inv.refresh_from_db()

        self.assertEqual(cc_inv.quantity_allocated, Decimal('80.0000'))
        self.assertEqual(cc_inv.quantity_available, Decimal('120.00'))
        self.assertEqual(oil_inv.quantity_allocated, Decimal('20.0000'))
        self.assertEqual(oil_inv.quantity_available, Decimal('80.00'))
        self.assertEqual(putty_inv.quantity_available, Decimal('0.00'))
        self.assertEqual(putty_inv.quantity_allocated, Decimal('0.0000'))
        self.assertEqual(StockTransaction.objects.filter(work_order=wo).count(), 0)

        # Phase 2: Incremental consumption step 1 (30.00 CC, 8.00 Oil)
        cc_line = wo.material_lines.get(component=raw_cc)
        oil_line = wo.material_lines.get(component=raw_oil)
        cc_line.quantity_actual = Decimal('30.00')
        cc_line.save(update_fields=['quantity_actual'])
        oil_line.quantity_actual = Decimal('8.00')
        oil_line.save(update_fields=['quantity_actual'])

        wo.process_inventory()

        cc_inv.refresh_from_db()
        oil_inv.refresh_from_db()
        self.assertEqual(cc_inv.quantity_available, Decimal('120.00'))
        self.assertEqual(cc_inv.quantity_allocated, Decimal('50.0000'))
        self.assertEqual(oil_inv.quantity_available, Decimal('80.00'))
        self.assertEqual(oil_inv.quantity_allocated, Decimal('12.0000'))

        # Phase 2: Incremental consumption step 2 (75.00 CC total -> 5.00 residual; 20.00 Oil total)
        cc_line.refresh_from_db()
        oil_line.refresh_from_db()
        cc_line.quantity_actual = Decimal('75.00')
        cc_line.save(update_fields=['quantity_actual'])
        oil_line.quantity_actual = Decimal('20.00')
        oil_line.save(update_fields=['quantity_actual'])

        wo.process_inventory()

        cc_inv.refresh_from_db()
        oil_inv.refresh_from_db()
        self.assertEqual(cc_inv.quantity_available, Decimal('120.00'))
        self.assertEqual(cc_inv.quantity_allocated, Decimal('5.0000'))
        self.assertEqual(oil_inv.quantity_available, Decimal('80.00'))
        self.assertEqual(oil_inv.quantity_allocated, Decimal('0.0000'))

        # Phase 3: Complete instructions and WorkOrder
        wo.instructions.all().update(status='COMPLETED')
        wo.actual_quantity_produced = Decimal('100.00')
        wo.status = 'COMPLETED'
        wo.save()
        wo.process_inventory()

        wo.refresh_from_db()
        cc_inv.refresh_from_db()
        oil_inv.refresh_from_db()
        putty_inv.refresh_from_db()

        self.assertTrue(wo.is_inventory_updated)
        self.assertEqual(cc_inv.quantity_allocated, Decimal('0.0000'))
        self.assertEqual(cc_inv.quantity_available, Decimal('125.00'))
        self.assertEqual(oil_inv.quantity_allocated, Decimal('0.0000'))
        self.assertEqual(oil_inv.quantity_available, Decimal('80.00'))
        self.assertEqual(putty_inv.quantity_allocated, Decimal('0.0000'))
        self.assertEqual(putty_inv.quantity_available, Decimal('100.00'))

        # StockTransaction ledger checks
        cc_txns = StockTransaction.objects.filter(
            work_order=wo,
            product=raw_cc,
            transaction_type='PRODUCTION_CONSUMPTION',
        ).order_by('transaction_id')
        self.assertEqual(
            list(cc_txns.values_list('quantity', flat=True)),
            [Decimal('-30.00'), Decimal('-45.00')],
        )
        self.assertEqual(
            cc_txns.aggregate(total=Sum('quantity'))['total'],
            Decimal('-75.00'),
        )

        oil_txns = StockTransaction.objects.filter(
            work_order=wo,
            product=raw_oil,
            transaction_type='PRODUCTION_CONSUMPTION',
        ).order_by('transaction_id')
        self.assertEqual(
            list(oil_txns.values_list('quantity', flat=True)),
            [Decimal('-8.00'), Decimal('-12.00')],
        )
        self.assertEqual(
            oil_txns.aggregate(total=Sum('quantity'))['total'],
            Decimal('-20.00'),
        )

        output_txns = StockTransaction.objects.filter(
            work_order=wo,
            product=finished_putty,
            transaction_type='PRODUCTION_OUTPUT',
        )
        self.assertEqual(output_txns.count(), 1)
        self.assertEqual(output_txns.first().quantity, Decimal('100.00'))
