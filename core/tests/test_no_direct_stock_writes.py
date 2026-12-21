"""
Guard and invariant tests for Gate 2, Step 2.1 (core/services/stock.py).

Covers:
- ARCH-07: Static guard ensuring zero direct writes to Inventory quantities/costs outside stock.py.
- ARCH-05: Inventory.valuation column dropped in favor of computed total_valuation and DB aggregate.
- FIN-08: Cumulative customer Return ceiling against DispatchRecord.quantity_dispatched.
- CON-05: Multi-warehouse location isolation across WorkOrder and DispatchRecord.
- CON-06: Atomic rollback of WorkOrder.status='COMPLETED' when reconciliation fails in recalculate_status().
"""

import re
from decimal import Decimal
from pathlib import Path

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from core.models import (
    Customer,
    DispatchRecord,
    Inventory,
    ProductionOrder,
    Return,
    SalesOrder,
    SalesOrderItem,
    WorkOrderInstruction,
)
from core.services import stock
from core.tests.factories import (
    BillOfMaterialFactory,
    FinishedProductFactory,
    RawProductFactory,
    WorkOrderFactory,
)


class NoDirectStockWritesTest(SimpleTestCase):
    """ARCH-07: Only core/services/stock.py may write Inventory quantities or instantiate Inventory rows."""

    ATTR_WRITE_PATTERN = re.compile(r'\.quantity_(available|allocated)\s*[-+]?=(?!=)')
    UPDATE_WRITE_PATTERN = re.compile(r'\.update\([^)]*quantity_(available|allocated)\s*=')
    DIRECT_CREATE_PATTERN = re.compile(r'Inventory\.objects\.(?:select_for_update\(\)\.)?(?:create|get_or_create)\(')

    def test_only_stock_service_writes_quantities(self):
        offenders = []
        core_root = Path(__file__).resolve().parents[1]
        for path in sorted(core_root.rglob('*.py')):
            if path.name == 'stock.py' or {'tests', 'migrations'} & set(path.parts):
                continue
            rel = path.relative_to(core_root.parent)
            for lineno, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith('#'):
                    continue
                if (
                    self.ATTR_WRITE_PATTERN.search(line)
                    or self.UPDATE_WRITE_PATTERN.search(line)
                    or self.DIRECT_CREATE_PATTERN.search(line)
                ):
                    offenders.append(f'{rel}:{lineno}: {stripped}')
        self.assertEqual(offenders, [], '\n'.join(offenders))


class ARCH05ComputedValuationTest(TestCase):
    """ARCH-05: Stored valuation column is dropped; valuation is computed dynamically."""

    def test_valuation_column_removed_and_property_computed_in_decimal(self):
        concrete_field_names = {f.name for f in Inventory._meta.concrete_fields}
        self.assertNotIn('valuation', concrete_field_names)

        raw = RawProductFactory()
        inv = stock.receive(
            raw,
            'Main Warehouse',
            Decimal('12.50'),
            Decimal('40.00'),
            reference='TEST-ARCH05',
            trigger_resume=False,
        )
        self.assertEqual(inv.total_valuation, Decimal('500.00'))


class FIN08ReturnCeilingTest(TestCase):
    """FIN-08: Cumulative returns on a DispatchRecord cannot exceed quantity_dispatched."""

    def test_cumulative_returns_exceeding_dispatched_quantity_raise_validation_error(self):
        fg = FinishedProductFactory(selling_price=Decimal('250.00'))
        stock.receive(
            fg,
            'Main Warehouse',
            Decimal('20.00'),
            Decimal('100.00'),
            reference='SEED-FG',
            movement='PRODUCTION_OUTPUT',
            trigger_resume=False,
        )
        customer = Customer.objects.create(
            customer_name='Ceiling Test Customer',
            contact_info='ceiling@example.com',
            shipping_address='Industrial Area',
        )
        so = SalesOrder.objects.create(customer=customer, status='APPROVED')
        soi = SalesOrderItem.objects.create(
            sales_order=so,
            product=fg,
            quantity_ordered=Decimal('10.00'),
        )
        dispatch_rec = DispatchRecord.objects.create(
            customer=customer,
            sales_order_item=soi,
            product=fg,
            quantity_dispatched=Decimal('10.00'),
            status='DELIVERED',
            source_location='Main Warehouse',
        )

        # First partial return of 6.00 units succeeds
        Return.objects.create(
            dispatch=dispatch_rec,
            customer=customer,
            quantity_returned=Decimal('6.00'),
            reason_for_return='Damaged tins',
            quality_control_status='APPROVED',
            return_warehouse_location='Main Warehouse',
        )

        # Second return of 5.00 units (6 + 5 = 11 > 10 dispatched) must fail
        with self.assertRaises(ValidationError):
            Return.objects.create(
                dispatch=dispatch_rec,
                customer=customer,
                quantity_returned=Decimal('5.00'),
                reason_for_return='Excess return attempt',
                quality_control_status='APPROVED',
                return_warehouse_location='Main Warehouse',
            )


class CON05LocationIsolationTest(TestCase):
    """CON-05: Stock operations strictly isolate balances by (product, location)."""

    def test_work_order_and_dispatch_respect_source_location(self):
        raw = RawProductFactory()
        fg = FinishedProductFactory(selling_price=Decimal('300.00'))
        bom = BillOfMaterialFactory(product=fg, items=[(raw, Decimal('1.0000'))])

        # Seed stock ONLY in 'Secondary Warehouse'; 'Main Warehouse' has 0
        stock.receive(
            raw,
            'Secondary Warehouse',
            Decimal('50.00'),
            Decimal('20.00'),
            reference='SEED-SEC',
            trigger_resume=False,
        )

        # WorkOrder targeting Main Warehouse must hold for shortage without touching Secondary Warehouse
        wo_main = WorkOrderFactory(
            product=fg,
            bill_of_material=bom,
            quantity_produced=Decimal('10.00'),
            source_location='Main Warehouse',
            status='DRAFT',
        )
        ok_main, _ = wo_main.start_production()
        self.assertFalse(ok_main)
        wo_main.refresh_from_db()
        self.assertEqual(wo_main.status, 'ON_HOLD_SHORTAGE')

        sec_inv = Inventory.objects.get(product=raw, location='Secondary Warehouse')
        self.assertEqual(sec_inv.quantity_available, Decimal('50.00'))
        self.assertEqual(sec_inv.quantity_allocated, Decimal('0.0000'))

        # WorkOrder targeting Secondary Warehouse succeeds and reserves from Secondary Warehouse
        wo_sec = WorkOrderFactory(
            product=fg,
            bill_of_material=bom,
            quantity_produced=Decimal('10.00'),
            source_location='Secondary Warehouse',
            status='DRAFT',
        )
        ok_sec, _ = wo_sec.start_production()
        self.assertTrue(ok_sec)
        sec_inv.refresh_from_db()
        self.assertEqual(sec_inv.quantity_available, Decimal('40.00'))
        self.assertEqual(sec_inv.quantity_allocated, Decimal('10.0000'))


class CON06AtomicCompletionRollbackTest(TestCase):
    """CON-06: Failed process_inventory() inside recalculate_status() rolls back status='COMPLETED'."""

    def test_recalculate_status_rolls_back_completed_status_on_stock_failure(self):
        raw = RawProductFactory()
        fg = FinishedProductFactory()
        bom = BillOfMaterialFactory(product=fg, items=[(raw, Decimal('1.0000'))])
        stock.receive(
            raw,
            'Main Warehouse',
            Decimal('10.00'),
            Decimal('15.00'),
            reference='SEED-CON06',
            trigger_resume=False,
        )

        wo = WorkOrderFactory(
            product=fg,
            bill_of_material=bom,
            quantity_produced=Decimal('10.00'),
            production_start_date=timezone.now().date(),
            status='DRAFT',
        )
        ProductionOrder.objects.create(
            product=fg,
            work_order=wo,
            quantity=Decimal('10.00'),
            status='READY_TO_START',
        )
        ok, _ = wo.start_production()
        self.assertTrue(ok)

        # Ensure an instruction exists and mark all instructions COMPLETED,
        # while setting actual consumption above total physical stock (25 > 10)
        if not wo.instructions.exists():
            WorkOrderInstruction.objects.create(
                work_order=wo,
                step_number=1,
                instruction_detail='Mix batch',
                status='IN_PROGRESS',
            )
        line = wo.material_lines.get(component=raw)
        line.quantity_actual = Decimal('25.00')
        line.save(update_fields=['quantity_actual'])

        WorkOrderInstruction.objects.filter(work_order=wo).update(status='COMPLETED')

        with self.assertRaises(stock.InsufficientStock):
            wo.recalculate_status()

        wo.refresh_from_db()
        self.assertEqual(wo.status, 'IN_PROGRESS')
        self.assertFalse(wo.is_inventory_updated)


class Step22And23InvariantsTest(TestCase):
    """Step 2.2 & 2.3 invariants: seeded sequence rollover (max + 1) and MAX_BOM_DEPTH = 10."""

    def test_seeded_document_sequence_emits_max_plus_one(self):
        from core.models import DocumentSequence, Supplier

        DocumentSequence.objects.update_or_create(
            document_type='SUPPLIER',
            defaults={'prefix': 'SUP', 'last_sequence': 41},
        )
        sup = Supplier.objects.create(
            name='Post-Seed Supplier',
            contact_info='seed@factory.local',
        )
        self.assertEqual(sup.supplier_code, 'SUP-0042')

    def test_bom_depth_above_ten_raises_validation_error(self):
        from core.models import MAX_BOM_DEPTH
        from core.services.mrp_services import explode_material_requirements
        from core.tests.factories import BOMItemFactory, IntermediateProductFactory

        # Build an 11-hop chain: P0 -> P1 -> ... -> P11 (11 > MAX_BOM_DEPTH = 10)
        nodes = [IntermediateProductFactory() for _ in range(MAX_BOM_DEPTH + 2)]
        boms = [BillOfMaterialFactory(product=p) for p in nodes[:-1]]

        # Connect P1 -> P2 -> ... -> P11 (depth 10 from P1, valid)
        for idx in range(1, len(boms)):
            BOMItemFactory(
                bom=boms[idx],
                component=nodes[idx + 1],
                quantity_required=Decimal('1.0000'),
            )

        # Adding P0 -> P1 creates depth 11 (> MAX_BOM_DEPTH = 10) and must fail
        with self.assertRaises(ValidationError):
            BOMItemFactory(
                bom=boms[0],
                component=nodes[1],
                quantity_required=Decimal('1.0000'),
            )

        # Explosion routine also enforces MAX_BOM_DEPTH when depth exceeds 10
        with self.assertRaises(ValidationError):
            explode_material_requirements(nodes[1], depth=1)
