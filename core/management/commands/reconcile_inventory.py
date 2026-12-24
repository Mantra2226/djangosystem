import logging
from decimal import Decimal, ROUND_HALF_UP
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Sum
from core.models import Inventory, Product, StockTransaction, WorkOrderMaterialLine

logger = logging.getLogger(__name__)
QUANT = Decimal('0.0001')


class Command(BaseCommand):
    help = (
        'Reconcile Inventory.quantity_available and quantity_allocated against '
        'StockTransaction ledger sums and active WorkOrder reservations.'
    )

    def handle(self, *args, **options):
        tx_totals = {
            (row['product_id'], row['location']): (row['total'] or Decimal('0.0000')).quantize(QUANT, rounding=ROUND_HALF_UP)
            for row in StockTransaction.objects.values('product_id', 'location').annotate(total=Sum('quantity'))
        }

        expected_alloc = {}
        active_lines = (
            WorkOrderMaterialLine.objects.select_related('work_order', 'work_order__bill_of_material')
            .filter(
                work_order__is_inventory_allocated=True,
                work_order__is_inventory_updated=False,
            )
            .exclude(work_order__status__in=['COMPLETED', 'CANCELLED'])
        )
        for line in active_lines:
            loc = (line.work_order.source_location or 'Main Warehouse').strip() or 'Main Warehouse'
            planned = line.quantity_allocated or line.quantity_expected or Decimal('0.0000')
            deducted = line.deducted_quantity or Decimal('0.0000')
            rem = max(Decimal('0.0000'), planned - deducted).quantize(QUANT, rounding=ROUND_HALF_UP)
            key = (line.component_id, loc)
            expected_alloc[key] = (expected_alloc.get(key, Decimal('0.0000')) + rem).quantize(QUANT, rounding=ROUND_HALF_UP)

        mismatches = []
        seen_keys = set()

        for inv in Inventory.objects.select_related('product').order_by('product_id', 'location'):
            key = (inv.product_id, inv.location)
            seen_keys.add(key)
            avail = (inv.quantity_available or Decimal('0.0000')).quantize(QUANT, rounding=ROUND_HALF_UP)
            alloc = (inv.quantity_allocated or Decimal('0.0000')).quantize(QUANT, rounding=ROUND_HALF_UP)
            on_hand = (avail + alloc).quantize(QUANT, rounding=ROUND_HALF_UP)

            ledger_sum = tx_totals.get(key, Decimal('0.0000'))
            exp_alloc = expected_alloc.get(key, Decimal('0.0000'))
            exp_avail = (ledger_sum - exp_alloc).quantize(QUANT, rounding=ROUND_HALF_UP)

            if on_hand != ledger_sum or alloc != exp_alloc or avail != exp_avail:
                err = (
                    f"[ERROR] Inventory mismatch for product '{inv.product.name}' "
                    f"(SKU={inv.product.sku}, id={inv.product_id}) at location='{inv.location}': "
                    f"available={avail} (expected {exp_avail}), allocated={alloc} (expected {exp_alloc}), "
                    f"on_hand={on_hand} vs ledger_sum={ledger_sum}."
                )
                logger.error(err)
                self.stderr.write(err)
                mismatches.append(err)

        # Also check any ledger (product_id, location) missing an Inventory row with non-zero sum
        for key, ledger_sum in sorted(tx_totals.items()):
            if key not in seen_keys and ledger_sum != Decimal('0.0000'):
                pid, loc = key
                prod = Product.objects.filter(pk=pid).first()
                pname = prod.name if prod else f'Product#{pid}'
                err = (
                    f"[ERROR] Missing Inventory row for product '{pname}' (id={pid}) "
                    f"at location='{loc}' with non-zero ledger_sum={ledger_sum}."
                )
                logger.error(err)
                self.stderr.write(err)
                mismatches.append(err)

        if mismatches:
            raise CommandError(f"reconcile_inventory failed with {len(mismatches)} discrepancy(ies).")

        ok_msg = f"reconcile_inventory passed: {len(seen_keys)} inventory row(s) verified with 0 discrepancies."
        logger.info(ok_msg)
        self.stdout.write(ok_msg)
