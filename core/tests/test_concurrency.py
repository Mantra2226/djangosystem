"""Concurrency and transaction safety tests (Gate 1, Steps 1.4 & 1.5)."""

from decimal import Decimal
from threading import Barrier, Lock, Thread

from django.db import connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from core.models import Inventory, WorkOrder
from core.tests.factories import (
    BillOfMaterialFactory,
    FinishedProductFactory,
    IntermediateProductFactory,
    InventoryFactory,
    RawProductFactory,
    WorkOrderFactory,
)


class CON01ConcurrentWorkOrderCodeTest(TransactionTestCase):
    """CON-01: Concurrent WorkOrder creation must yield distinct codes with zero IntegrityError."""

    def test_twenty_threads_generate_distinct_work_order_codes(self):
        product = FinishedProductFactory()
        bom = BillOfMaterialFactory(product=product, items=1)
        start_date = timezone.now().date()

        worker_count = 20
        barrier = Barrier(worker_count, timeout=15)
        lock = Lock()
        codes = []
        errors = []

        def worker():
            try:
                barrier.wait()
                wo = WorkOrder.objects.create(
                    product_id=product.pk,
                    bill_of_material_id=bom.pk,
                    quantity_produced=Decimal('10.00'),
                    production_start_date=start_date,
                    status='DRAFT',
                )
                with lock:
                    codes.append(wo.work_order_code)
            except Exception as exc:
                with lock:
                    errors.append(exc)
            finally:
                connection.close()

        threads = [Thread(target=worker) for _ in range(worker_count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [], f"Concurrent WorkOrder creation raised errors: {errors}")
        self.assertEqual(len(codes), worker_count)
        self.assertEqual(len(set(codes)), worker_count)


class CON03ConcurrentStartProductionTest(TransactionTestCase):
    """CON-03: Two WorkOrders competing for the same stock -> one starts, one goes on hold."""

    def test_two_work_orders_competing_for_same_stock(self):
        raw = RawProductFactory()
        inv = InventoryFactory(
            product=raw,
            location='Main Warehouse',
            quantity_available=Decimal('100.00'),
            quantity_allocated=Decimal('0.0000'),
        )
        finished = FinishedProductFactory()
        bom = BillOfMaterialFactory(
            product=finished,
            items=[(raw, Decimal('1.0000'))],
        )
        wo1 = WorkOrderFactory(
            product=finished,
            bill_of_material=bom,
            quantity_produced=Decimal('80.00'),
            status='DRAFT',
        )
        wo2 = WorkOrderFactory(
            product=finished,
            bill_of_material=bom,
            quantity_produced=Decimal('80.00'),
            status='DRAFT',
        )

        barrier = Barrier(2, timeout=15)
        lock = Lock()
        results = []
        errors = []

        def worker(wo_pk):
            try:
                barrier.wait()
                wo = WorkOrder.objects.get(pk=wo_pk)
                outcome = wo.start_production()
                with lock:
                    results.append((wo_pk, outcome))
            except Exception as exc:
                with lock:
                    errors.append((wo_pk, exc))
            finally:
                connection.close()

        threads = [Thread(target=worker, args=(pk,)) for pk in (wo1.pk, wo2.pk)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [], f"Unexpected errors during concurrent start_production: {errors}")
        wo1.refresh_from_db()
        wo2.refresh_from_db()
        inv.refresh_from_db()

        self.assertEqual(sorted([wo1.status, wo2.status]), ['IN_PROGRESS', 'ON_HOLD_SHORTAGE'])
        self.assertEqual(inv.quantity_allocated, Decimal('80.0000'))


class CON04ConcurrentBrandNewProductReceiptTest(TransactionTestCase):
    """CON-04: Concurrent receipts for a brand-new product produce one Inventory row with full qty."""

    def test_two_threads_receive_brand_new_product_into_single_inventory_row(self):
        brand_new_product = IntermediateProductFactory()
        self.assertEqual(Inventory.objects.filter(product=brand_new_product).count(), 0)

        wo1 = WorkOrderFactory(
            product=brand_new_product,
            bill_of_material=None,
            quantity_produced=Decimal('25.00'),
            status='DRAFT',
        )
        wo2 = WorkOrderFactory(
            product=brand_new_product,
            bill_of_material=None,
            quantity_produced=Decimal('25.00'),
            status='DRAFT',
        )
        WorkOrder.objects.filter(pk__in=[wo1.pk, wo2.pk]).update(
            status='COMPLETED',
            actual_quantity_produced=Decimal('25.00'),
            production_end_date=timezone.now(),
        )
        self.assertEqual(Inventory.objects.filter(product=brand_new_product).count(), 0)

        barrier = Barrier(2, timeout=15)
        lock = Lock()
        errors = []

        def worker(wo_pk):
            try:
                barrier.wait()
                wo = WorkOrder.objects.get(pk=wo_pk)
                wo.process_inventory()
            except Exception as exc:
                with lock:
                    errors.append((wo_pk, exc))
            finally:
                connection.close()

        threads = [Thread(target=worker, args=(pk,)) for pk in (wo1.pk, wo2.pk)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [], f"Concurrent receipt raised errors: {errors}")
        inv_qs = Inventory.objects.filter(product=brand_new_product, location='Main Warehouse')
        self.assertEqual(inv_qs.count(), 1)
        inv = inv_qs.first()
        self.assertEqual(inv.quantity_available, Decimal('50.00'))


class ConcurrentDeductTest(TransactionTestCase):
    """Step 1.5: Concurrency test pattern for central stock service (PostgreSQL 16 target)."""

    def test_two_threads_cannot_overdraw(self):
        try:
            from core.services.stock import InsufficientStock, deduct
        except ModuleNotFoundError as exc:
            self.fail(f"Step 2.1 stock service missing ({exc}): implement core/services/stock.py")

        inv = InventoryFactory(quantity_available=Decimal('10.00'))
        barrier = Barrier(2, timeout=15)
        lock = Lock()
        results = []
        errors = []

        def worker():
            try:
                barrier.wait()
                with transaction.atomic():
                    deduct(inv.product, inv.location, Decimal('7.00'), reference='TEST')
                with lock:
                    results.append('ok')
            except InsufficientStock:
                with lock:
                    results.append('fail')
            except Exception as exc:
                with lock:
                    errors.append(exc)
            finally:
                connection.close()

        threads = [Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [], f"Unexpected errors in concurrent deduct: {errors}")
        self.assertEqual(sorted(results), ['fail', 'ok'])
        inv.refresh_from_db()
        self.assertEqual(inv.quantity_available, Decimal('3.00'))
