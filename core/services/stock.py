"""
CENTRAL STOCK SERVICE (core/services/stock.py)

Single sanctioned gateway for all Inventory mutations (quantity_available,
quantity_allocated, and unit_cost). Enforces:
- Disjoint two-bucket stock model (quantity_available = free unreserved stock;
  quantity_allocated = active WIP reserved stock).
- Strict fixed-point Decimal arithmetic (zero float math).
- PostgreSQL savepoint-safe row initialization via bulk_create(ignore_conflicts=True) (CON-04).
- Deterministic ascending primary-key (Inventory_id) row locking inside transaction.atomic().
- AVCO recalculation exclusively on inbound physical receipts (FIN-05).
- Post-commit auto-resume scheduling with skip_locked=True and external error logging (CON-02).
"""

import threading
from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import F, Sum

DEFAULT_LOCATION = 'Main Warehouse'
QTY_QUANT = Decimal('0.01')
ALLOC_QUANT = Decimal('0.0001')
# Matches Inventory.unit_cost (decimal_places=4) widened in Gate 2 Step 2.4.
COST_QUANT = Decimal('0.0001')

_resume_guard = threading.local()


class InsufficientStock(Exception):
    """Raised when an operation attempts to reserve, consume, or deduct more stock than available."""

    def __init__(self, message, product=None, location=None, required=None, available=None):
        super().__init__(message)
        self.product = product
        self.location = location
        self.required = required
        self.available = available


def _require_decimal(value, field_name):
    """Enforce fixed-point Decimal values; reject float inputs."""
    if isinstance(value, float):
        raise TypeError(f"{field_name} must be a Decimal, never float.")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, str)):
        return Decimal(value)
    raise TypeError(f"{field_name} must be a Decimal, got {type(value).__name__}.")


def _normalize_location(location):
    loc = (location or '').strip()
    return loc if loc else DEFAULT_LOCATION


def _resolve_product_id(product):
    return product.pk if hasattr(product, 'pk') else int(product)


def _resolve_product(product):
    if hasattr(product, 'pk'):
        return product
    from core.models import Product
    return Product.objects.get(pk=int(product))


def _ensure_rows_exist(product_ids, location):
    """
    Create missing (product, location) Inventory rows using ON CONFLICT DO NOTHING
    so concurrent transactions on PostgreSQL never abort an outer transaction (CON-04).
    """
    from core.models import Inventory

    loc = _normalize_location(location)
    unique_pids = sorted({int(pid) for pid in product_ids if pid is not None})
    if not unique_pids:
        return

    existing_ids = set(
        Inventory.objects.filter(product_id__in=unique_pids, location=loc)
        .values_list('product_id', flat=True)
    )
    missing_ids = [pid for pid in unique_pids if pid not in existing_ids]
    if missing_ids:
        Inventory.objects.bulk_create(
            [
                Inventory(
                    product_id=pid,
                    location=loc,
                    unit_cost=Decimal('0.0000'),
                    quantity_available=Decimal('0.0000'),
                    quantity_allocated=Decimal('0.0000'),
                )
                for pid in missing_ids
            ],
            ignore_conflicts=True,
        )


def ensure_inventory(product, location=DEFAULT_LOCATION):
    """
    Idempotently ensure an Inventory row exists for (product, location) with 0.00
    defaults without ever overwriting existing balances.
    """
    from core.models import Inventory

    loc = _normalize_location(location)
    pid = _resolve_product_id(product)
    _ensure_rows_exist([pid], loc)
    return Inventory.objects.get(product_id=pid, location=loc)


def locked_inventory(product, location=DEFAULT_LOCATION):
    """
    Ensure the (product, location) Inventory row exists, then acquire a row-level
    FOR UPDATE lock. Must be called inside transaction.atomic().
    """
    from core.models import Inventory

    loc = _normalize_location(location)
    pid = _resolve_product_id(product)
    _ensure_rows_exist([pid], loc)
    return Inventory.objects.select_for_update().get(product_id=pid, location=loc)


def lock_inventories(products, location=DEFAULT_LOCATION):
    """
    Ensure Inventory rows exist for all products at location and acquire row-level
    FOR UPDATE locks in deterministic ascending primary-key (Inventory_id) order.
    Returns dict mapping product_id -> locked Inventory instance.
    """
    from core.models import Inventory

    loc = _normalize_location(location)
    pids = [_resolve_product_id(p) for p in products if p is not None]
    _ensure_rows_exist(pids, loc)
    locked_rows = list(
        Inventory.objects.select_for_update()
        .filter(product_id__in=pids, location=loc)
        .order_by('pk')
    )
    return {inv.product_id: inv for inv in locked_rows}


def _ledger(
    inv,
    delta,
    movement,
    reference='',
    *,
    location=None,
    work_order=None,
    dispatch_record=None,
    notes='',
):
    from core.models import StockTransaction

    loc = _normalize_location(location or inv.location)
    qty = _require_decimal(delta, 'delta').quantize(QTY_QUANT, rounding=ROUND_HALF_UP)
    return StockTransaction.objects.create(
        product_id=inv.product_id,
        location=loc,
        quantity=qty,
        transaction_type=movement,
        reference=str(reference or '')[:128],
        work_order=work_order,
        dispatch_record=dispatch_record,
        notes=notes or '',
    )


@transaction.atomic
def receive(
    product,
    location,
    qty,
    unit_cost,
    reference='',
    *,
    movement='RECEIPT',
    work_order=None,
    dispatch_record=None,
    notes='',
    trigger_resume=True,
):
    """
    Receive physical stock into (product, location), recalculate moving-average
    unit_cost (AVCO), record a StockTransaction, and schedule post-commit held-order
    resumption. This is the ONLY code path permitted to update Inventory.unit_cost.
    """
    qty_dec = _require_decimal(qty, 'qty')
    cost_dec = _require_decimal(unit_cost, 'unit_cost')
    if qty_dec <= Decimal('0.00'):
        raise ValueError('Receipt quantity must be positive.')
    if cost_dec < Decimal('0.00'):
        raise ValueError('Receipt unit_cost cannot be negative.')

    loc = _normalize_location(location)
    inv = locked_inventory(product, loc)

    old_qty = inv.quantity_available or Decimal('0.00')
    old_cost = inv.unit_cost or Decimal('0.00')
    new_qty = (old_qty + qty_dec).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)

    if new_qty > Decimal('0.00'):
        weighted_cost = ((old_qty * old_cost) + (qty_dec * cost_dec)) / new_qty
        new_cost = weighted_cost.quantize(COST_QUANT, rounding=ROUND_HALF_UP)
    else:
        new_cost = cost_dec.quantize(COST_QUANT, rounding=ROUND_HALF_UP)

    inv.quantity_available = new_qty
    inv.unit_cost = new_cost
    inv.save(update_fields=['quantity_available', 'unit_cost', 'last_updated'])

    st = _ledger(
        inv,
        qty_dec,
        movement,
        reference,
        location=loc,
        work_order=work_order,
        dispatch_record=dispatch_record,
        notes=notes,
    )
    inv._last_transaction = st

    if trigger_resume and not getattr(_resume_guard, 'active', False):
        transaction.on_commit(resume_held_orders)

    return inv


@transaction.atomic
def deduct(
    product,
    location,
    qty,
    reference='',
    *,
    movement='PRODUCTION_CONSUMPTION',
    work_order=None,
    dispatch_record=None,
    notes='',
):
    """
    Atomically deduct unreserved physical stock without altering unit_cost (FIN-02, FIN-05).
    Raises InsufficientStock if quantity_available < qty.
    """
    from core.models import Inventory

    qty_dec = _require_decimal(qty, 'qty')
    if qty_dec <= Decimal('0.00'):
        raise ValueError('Deduction quantity must be positive.')

    loc = _normalize_location(location)
    pid = _resolve_product_id(product)

    updated = Inventory.objects.filter(
        product_id=pid,
        location=loc,
        quantity_available__gte=qty_dec,
    ).update(quantity_available=F('quantity_available') - qty_dec)

    if not updated:
        prod_obj = _resolve_product(product)
        avail = (
            Inventory.objects.filter(product_id=pid, location=loc)
            .values_list('quantity_available', flat=True)
            .first()
            or Decimal('0.00')
        )
        raise InsufficientStock(
            f"{prod_obj} at {loc}: need {qty_dec}, available {avail}",
            product=prod_obj,
            location=loc,
            required=qty_dec,
            available=avail,
        )

    inv = Inventory.objects.get(product_id=pid, location=loc)
    return _ledger(
        inv,
        -qty_dec,
        movement,
        reference,
        location=loc,
        work_order=work_order,
        dispatch_record=dispatch_record,
        notes=notes,
    )


@transaction.atomic
def reserve(product, location, qty, reference=''):
    """
    Atomically shift qty from quantity_available (free stock) into quantity_allocated
    (active WIP reservation) in one statement (CON-03). Emits zero StockTransaction rows
    to preserve the two-bucket WOC-0041 ledger contract.
    """
    from core.models import Inventory

    qty_dec = _require_decimal(qty, 'qty')
    if qty_dec < Decimal('0.00'):
        raise ValueError('Reservation quantity cannot be negative.')

    loc = _normalize_location(location)
    pid = _resolve_product_id(product)

    if qty_dec == Decimal('0.00'):
        return locked_inventory(product, loc)

    _ensure_rows_exist([pid], loc)

    updated = Inventory.objects.filter(
        product_id=pid,
        location=loc,
        quantity_available__gte=qty_dec,
    ).update(
        quantity_available=F('quantity_available') - qty_dec,
        quantity_allocated=F('quantity_allocated') + qty_dec,
    )

    if not updated:
        prod_obj = _resolve_product(product)
        avail = (
            Inventory.objects.filter(product_id=pid, location=loc)
            .values_list('quantity_available', flat=True)
            .first()
            or Decimal('0.00')
        )
        raise InsufficientStock(
            f"Insufficient stock for '{prod_obj.name}' at {loc}: available={avail}, required={qty_dec}.",
            product=prod_obj,
            location=loc,
            required=qty_dec,
            available=avail,
        )

    return Inventory.objects.get(product_id=pid, location=loc)


@transaction.atomic
def release(product, location, qty, reference=''):
    """
    Atomically release unconsumed quantity_allocated back into quantity_available.
    Emits zero StockTransaction rows (internal bucket shift).
    """
    from core.models import Inventory

    qty_dec = _require_decimal(qty, 'qty')
    if qty_dec < Decimal('0.00'):
        raise ValueError('Release quantity cannot be negative.')

    loc = _normalize_location(location)
    pid = _resolve_product_id(product)

    if qty_dec == Decimal('0.00'):
        return locked_inventory(product, loc)

    updated = Inventory.objects.filter(
        product_id=pid,
        location=loc,
        quantity_allocated__gte=qty_dec,
    ).update(
        quantity_allocated=F('quantity_allocated') - qty_dec,
        quantity_available=F('quantity_available') + qty_dec,
    )

    if not updated:
        prod_obj = _resolve_product(product)
        alloc = (
            Inventory.objects.filter(product_id=pid, location=loc)
            .values_list('quantity_allocated', flat=True)
            .first()
            or Decimal('0.0000')
        )
        raise InsufficientStock(
            f"Cannot release {qty_dec} allocated units for '{prod_obj.name}' at {loc} (allocated={alloc}).",
            product=prod_obj,
            location=loc,
            required=qty_dec,
            available=alloc,
        )

    return Inventory.objects.get(product_id=pid, location=loc)


@transaction.atomic
def consume_reserved(
    product,
    location,
    qty,
    reference='',
    *,
    movement='PRODUCTION_CONSUMPTION',
    work_order=None,
    notes='',
):
    """
    Consume qty during production (Phase 2 / Phase 3): draws from quantity_allocated
    first, spilling any over-consumption excess into quantity_available only if
    sufficient free stock exists; otherwise raises InsufficientStock.
    """
    from core.models import Inventory

    qty_dec = _require_decimal(qty, 'qty')
    if qty_dec <= Decimal('0.00'):
        raise ValueError('Consumed quantity must be positive.')

    loc = _normalize_location(location)
    inv = locked_inventory(product, loc)

    from_allocated = min(inv.quantity_allocated or Decimal('0.0000'), qty_dec)
    from_available = (qty_dec - from_allocated).quantize(QTY_QUANT, rounding=ROUND_HALF_UP)

    if (inv.quantity_available or Decimal('0.00')) < from_available:
        prod_obj = _resolve_product(product)
        raise InsufficientStock(
            f"Insufficient stock to consume {qty_dec} of '{prod_obj.name}' at {loc}: "
            f"allocated={inv.quantity_allocated}, available={inv.quantity_available}.",
            product=prod_obj,
            location=loc,
            required=qty_dec,
            available=(inv.quantity_allocated or Decimal('0.0000')) + (inv.quantity_available or Decimal('0.00')),
        )

    updated = Inventory.objects.filter(
        pk=inv.pk,
        quantity_allocated__gte=from_allocated,
        quantity_available__gte=from_available,
    ).update(
        quantity_allocated=F('quantity_allocated') - from_allocated,
        quantity_available=F('quantity_available') - from_available,
    )
    if not updated:
        prod_obj = _resolve_product(product)
        raise InsufficientStock(
            f"Concurrent stock contention consuming {qty_dec} of '{prod_obj.name}' at {loc}.",
            product=prod_obj,
            location=loc,
            required=qty_dec,
        )

    inv.refresh_from_db()
    return _ledger(
        inv,
        -qty_dec,
        movement,
        reference,
        location=loc,
        work_order=work_order,
        notes=notes,
    )


@transaction.atomic
def dispatch(product, location, qty, reference='', *, dispatch_record=None, notes=''):
    """Deduct stock for an outbound customer shipment."""
    return deduct(
        product,
        location,
        qty,
        reference=reference,
        movement='SHIPMENT',
        dispatch_record=dispatch_record,
        notes=notes,
    )


@transaction.atomic
def return_to_stock(
    product,
    location,
    qty,
    reference='',
    *,
    movement='ADJUSTMENT',
    dispatch_record=None,
    work_order=None,
    notes='',
    trigger_resume=True,
):
    """
    Return physical goods (customer RMA or reversed shipment) to quantity_available
    without mutating unit_cost (FIN-05).
    """
    from core.models import Inventory

    qty_dec = _require_decimal(qty, 'qty')
    if qty_dec <= Decimal('0.00'):
        raise ValueError('Return quantity must be positive.')

    loc = _normalize_location(location)
    inv = locked_inventory(product, loc)

    Inventory.objects.filter(pk=inv.pk).update(
        quantity_available=F('quantity_available') + qty_dec
    )
    inv.refresh_from_db()

    st = _ledger(
        inv,
        qty_dec,
        movement,
        reference,
        location=loc,
        dispatch_record=dispatch_record,
        work_order=work_order,
        notes=notes,
    )

    if trigger_resume and not getattr(_resume_guard, 'active', False):
        transaction.on_commit(resume_held_orders)

    return st


@transaction.atomic
def adjust(
    product,
    location,
    delta,
    reference='',
    *,
    movement='ADJUSTMENT',
    work_order=None,
    notes='',
    created_by=None,
    approved_by=None,
):
    """
    Apply a positive or negative manual/supervisor stock adjustment without
    modifying unit_cost. Negative deltas enforce the non-negative floor.
    When approved_by is supplied (manual stock adjustment), enforces
    core.can_adjust_stock and maker-checker separation (created_by != approved_by).
    """
    from django.core.exceptions import PermissionDenied, ValidationError

    if approved_by is not None:
        if not (getattr(approved_by, 'is_authenticated', False) and approved_by.has_perm('core.can_adjust_stock')):
            raise PermissionDenied("Approver lacks 'core.can_adjust_stock' permission.")
        if created_by is not None and getattr(created_by, 'pk', created_by) == getattr(approved_by, 'pk', approved_by):
            raise ValidationError("Maker-checker violation: created_by and approved_by cannot be the same user.")

    delta_dec = _require_decimal(delta, 'delta')
    if delta_dec == Decimal('0.00'):
        return None
    if delta_dec > Decimal('0.00'):
        return return_to_stock(
            product,
            location,
            delta_dec,
            reference=reference,
            movement=movement,
            work_order=work_order,
            notes=notes,
            trigger_resume=False,
        )
    return deduct(
        product,
        location,
        -delta_dec,
        reference=reference,
        movement=movement,
        work_order=work_order,
        notes=notes,
    )


def resume_held_orders():
    """
    Post-commit hook replacing the synchronous Inventory post_save signal storm (CON-02).
    Evaluates held ProductionOrders one by one under select_for_update(skip_locked=True)
    with critical error logging outside rolled-back blocks.
    """
    from core.models import Inventory, ProductionOrder
    from core.services.logging_service import log_execution_event

    if getattr(_resume_guard, 'active', False):
        return []

    _resume_guard.active = True
    resumed_orders = []
    try:
        candidate_ids = list(
            ProductionOrder.objects.filter(
                status__in=['ON_HOLD_SHORTAGE', 'PARTIALLY_RESOLVED', 'AWAITING_PROCUREMENT']
            )
            .order_by('pk')
            .values_list('pk', flat=True)
        )

        for pk in candidate_ids:
            po_ref = None
            try:
                with transaction.atomic():
                    po = (
                        ProductionOrder.objects.select_for_update(skip_locked=True)
                        .filter(
                            pk=pk,
                            status__in=['ON_HOLD_SHORTAGE', 'PARTIALLY_RESOLVED', 'AWAITING_PROCUREMENT'],
                        )
                        .first()
                    )
                    if po is None:
                        continue
                    po_ref = po

                    target_loc = DEFAULT_LOCATION
                    if po.work_order_id and getattr(po, 'work_order', None):
                        target_loc = _normalize_location(getattr(po.work_order, 'source_location', DEFAULT_LOCATION))

                    for item in po.items.filter(resolution_status='PO_DRAFTED'):
                        available_unallocated = (
                            Inventory.objects.filter(product=item.raw_material, location=target_loc)
                            .aggregate(total=Sum('quantity_available'))['total']
                            or Decimal('0.00')
                        )
                        if available_unallocated >= item.planned_quantity:
                            item.resolution_status = 'NO_SHORTAGE'
                            item.shortage_quantity = Decimal('0.00')
                            item.save(update_fields=['resolution_status', 'shortage_quantity'])

                    po.evaluate_mrp()
                    po.update_mrp_resolution_state()
                    po.refresh_from_db()

                    if po.status in ['READY_TO_START', 'MRP_RESOLVED'] and not po.has_unresolved_shortages:
                        resume_note = (
                            f"[MRP AUTO-RESUMED] Stock sufficiency verified. "
                            f"Order status transitioned to {po.get_status_display()}."
                        )
                        po.notes = f"{po.notes or ''}\n{resume_note}".strip()
                        po.save(update_fields=['notes'])
                        resumed_orders.append(po)

                        log_execution_event(
                            process_type='AUTO_RESUME',
                            message=(
                                f"Stock replenishment verified. Auto-resumed Production Order "
                                f"{po.production_order_code or po.pk} to {po.get_status_display()}."
                            ),
                            level='INFO',
                            details={
                                'production_order_id': po.pk,
                                'production_order_code': po.production_order_code,
                                'new_status': po.status,
                                'resolution_applied': po.resolution_applied,
                            },
                            production_order=po,
                            work_order=po.work_order,
                        )
            except Exception as exc:
                # Log outside the rolled-back atomic block so PEL-XXXXX audit record persists
                log_execution_event(
                    process_type='AUTO_RESUME',
                    message=f"Failed to evaluate held ProductionOrder #{pk} during post-commit resume: {exc}",
                    level='ERROR',
                    details={
                        'production_order_id': pk,
                        'error': str(exc),
                        'error_type': exc.__class__.__name__,
                    },
                    production_order=po_ref,
                )
        return resumed_orders
    finally:
        _resume_guard.active = False
