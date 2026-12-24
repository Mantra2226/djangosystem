from datetime import datetime
from itertools import product
import secrets
from sys import prefix
from django.db import models, transaction
from django.core.exceptions import ValidationError, ObjectDoesNotExist
from decimal import Decimal, ROUND_HALF_UP
from django.utils.text import slugify
from django.core.validators import MinValueValidator
from django.db.models import Q, Sum
from django.utils import timezone
from django.apps import apps
from django.conf import settings

class Supplier(models.Model):
    supplier_id = models.AutoField(primary_key=True)
    supplier_code = models.CharField(
        max_length=20,
        unique=True,
        editable=False,
        blank=True,
        null=True,
        help_text="Unique supplier code (e.g. SUP-0001), auto-generated if left blank."
    )
    name = models.CharField(max_length=255)
    contact_info = models.TextField()

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.supplier_code:
                self.supplier_code = DocumentSequence.get_next_number(
                    'SUPPLIER',
                    'SUP',
                    period_format='',
                    padding=4,
                )
            super().save(*args, **kwargs)

    def __str__(self):
        if self.supplier_code:
            return f"{self.supplier_code} - {self.name}"
        return self.name


class Product(models.Model):
    PRODUCT_TYPE_CHOICES = [
        ('RAW', 'Raw Material'),
        ('FINISHED', 'Finished Good'),
        ('INTERMEDIATE', 'component / sub-assembly'),
    ]
    product_id = models.AutoField(primary_key=True)
    product_type = models.CharField(max_length=20, choices=PRODUCT_TYPE_CHOICES, default='FINISHED')
    sku = models.CharField(max_length=100, unique=True, blank=True, help_text="Stock Keeping Unit, auto-generated if left blank.")
    supplier = models.ForeignKey('Supplier', on_delete=models.PROTECT, blank=True, null=True, related_name='products')
    name = models.CharField(max_length=255)
    category = models.CharField(max_length=255)
    unit_of_measurement = models.CharField(max_length=255)
    selling_price = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True, help_text="Required for Finished Goods. Allowed for Sub-assemblies/Intermediates. Leave blank for raw materials.")
    # Added field-level validation rules
    def clean(self):       
        super().clean()
        # 1. Ensure Finished Goods always have a selling price
        if self.product_type == 'FINISHED' and self.selling_price is None:
            raise ValidationError({
                'selling_price': "Finished Goods must have a valid selling price."
            })
        # 2. Automatically clear selling price if the item is Raw Material
        if self.product_type == 'RAW' and self.selling_price is not None:
            self.selling_price = None

        if self.product_type == 'RAW' and not self.supplier:
            raise ValidationError({'supplier': 'Raw materials must have an associated supplier.'})
        
        if self.product_type in ['FINISHED', 'INTERMEDIATE'] and self.supplier:
            raise ValidationError({'supplier': 'Finished and intermediate goods cannot have an externally associated supplier.'})
        
        
    def save(self, *args, **kwargs):
        is_new = self.pk is None
        previously_completed = False

        if not is_new:
            previously_completed = Product.objects.filter(pk=self.pk, product_type='FINISHED').exists()

        prefix_map = {
            'RAW': 'RM',
            'FINISHED': 'FG',
            'INTERMEDIATE': 'INT',
        }

        with transaction.atomic():
            # Auto-generate SKU atomically via DocumentSequence if not provided
            if not self.sku:
                type_key = self.product_type if self.product_type in prefix_map else 'UNK'
                prefix = prefix_map.get(self.product_type, 'UNK')
                base_sku = slugify(self.name).replace('-', '').upper()[:10]
                sku_prefix = f"{prefix}-{base_sku}" if base_sku else prefix
                self.sku = DocumentSequence.get_next_number(
                    f"PRODUCT_{type_key}",
                    prefix,
                    period_format='',
                    padding=4,
                    override_prefix=sku_prefix,
                )

            self.full_clean()  # Ensure validation is performed before saving
            super().save(*args, **kwargs)

            # If the product is a finished good and it was not previously completed, ensure a Main Warehouse inventory row exists
            if self.product_type == 'FINISHED' and not previously_completed:
                from core.services import stock
                stock.ensure_inventory(self, location='Main Warehouse')
    # Essential for making dropdown menus and lists readable in the dashboard
    def __str__(self):
        return f"{self.name} ({self.get_product_type_display()}) - SKU: {self.sku}" 

class PurchaseOrder(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        SENT = 'SENT', 'Sent to Supplier'
        PARTIAL = 'PARTIAL', 'Partially Received'
        RECEIVED = 'RECEIVED', 'Fully Received / Completed'
        CANCELLED = 'CANCELLED', 'Cancelled'

    STATUS_CHOICES = Status.choices
    po_id = models.AutoField(primary_key=True)
    po_number = models.CharField(max_length=100, unique=True, editable=False, help_text="System generated unique purchase order number.")
    supplier = models.ForeignKey('Supplier', on_delete=models.PROTECT, related_name='purchase_orders')
    order_date = models.DateField(auto_now_add=True, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True)
    notes = models.TextField(blank=True, help_text="Delivery instructions or terms")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='created_purchase_orders',
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='approved_purchase_orders',
    )

    def update_delivery_status(self, save=True):
        """
        Recalculates and updates PO status automatically:
        - DRAFT -> remains DRAFT until reviewed and confirmed/saved by operator
        - CANCELLED -> remains CANCELLED unless manually changed
        - items exist and total_received == 0 -> SENT
        - 0 < total_received < total_ordered -> PARTIAL
        - total_received >= total_ordered (> 0) -> RECEIVED
        """
        if self.status in ['CANCELLED', 'DRAFT']:
            return self.status

        if not self.pk:
            return self.status

        items = list(self.items.all())
        if not items:
            new_status = self.status
        else:
            total_ordered = sum((item.quantity_ordered or Decimal('0.00')) for item in items)
            total_received = sum((item.quantity_received or Decimal('0.00')) for item in items)

            if total_ordered <= Decimal('0.00'):
                new_status = self.status
            elif total_received <= Decimal('0.00'):
                new_status = 'SENT'
            elif total_received < total_ordered:
                new_status = 'PARTIAL'
            else:
                new_status = 'RECEIVED'

        if self.status != new_status:
            self.status = new_status
            if save:
                PurchaseOrder.objects.filter(pk=self.pk).update(status=new_status)
        return new_status

    def sync_received_quantities(self):
        """
        Recalculates quantity_received for all items on this Purchase Order based on linked DELIVERED ProcurementOrders,
        and updates the Purchase Order status automatically.
        """
        if not self.pk:
            return

        for item in self.items.all():
            total_received = ProcurementOrder.objects.filter(
                purchase_order=self,
                product=item.product,
                status='DELIVERED'
            ).aggregate(total=Sum('quantity'))['total'] or Decimal('0.00')

            if item.quantity_received != total_received:
                item.quantity_received = total_received
                item.save(update_fields=['quantity_received'])

        if self.status != 'DRAFT':
            self.update_delivery_status(save=True)

    def clean(self):
        super().clean()
        if self.created_by_id and self.approved_by_id and self.created_by_id == self.approved_by_id:
            raise ValidationError({
                'approved_by': "Maker-checker violation: The user who created a Purchase Order cannot approve it."
            })

        # If an operator sets the status to a received state, check the line items
        if self.status in ['PARTIAL', 'RECEIVED']:
            if self.pk:
                total_received = self.items.aggregate(total=Sum('quantity_received'))['total'] or Decimal('0.00')
                if total_received <= Decimal('0.00'):
                    raise ValidationError({
                        'status': f"Cannot set status to '{self.get_status_display()}' because "
                                  f"no items have been marked as received yet. Please log and deliver "
                                  f"a Procurement Order for this PO first."
                    })
            else:
                raise ValidationError({
                    'status': "A brand new Purchase Order cannot be created as Partially or Fully Received. "
                              "It must start as 'Draft' or 'Sent to Supplier'."
                })

    def approve(self, approver):
        from django.core.exceptions import PermissionDenied
        if not (approver and getattr(approver, 'is_authenticated', False)):
            raise PermissionDenied("An authenticated approver is required.")
        if not (
            approver.is_superuser
            or approver.has_perm('core.change_procurementorder')
            or approver.has_perm('core.can_approve_over_delivery')
        ):
            raise PermissionDenied("User lacks permission to approve Purchase Orders.")
        if self.created_by_id and self.created_by_id == approver.pk:
            raise ValidationError({
                'approved_by': "Maker-checker violation: The user who created a Purchase Order cannot approve it."
            })
        self.approved_by = approver
        if self.status == self.Status.DRAFT:
            self.status = self.Status.SENT
        self.save()
        return self

    def save(self, *args, **kwargs):
        if self.created_by_id and self.approved_by_id and self.created_by_id == self.approved_by_id:
            raise ValidationError({
                'approved_by': "Maker-checker violation: The user who created a Purchase Order cannot approve it."
            })
        with transaction.atomic():
            if not self.po_number:
                ref_date = self.order_date or timezone.now()
                year_str = ref_date.strftime('%Y') if hasattr(ref_date, 'strftime') else str(timezone.now().year)
                self.po_number = DocumentSequence.get_next_number(
                    f"PURCHASE_ORDER_{year_str}",
                    'PO',
                    target_date=ref_date,
                    period_format='%Y',
                    padding=5,
                )

            super().save(*args, **kwargs)

            if self.pk and self.status not in ('DRAFT', 'CANCELLED'):
                self.update_delivery_status(save=True)

    def __str__(self):
        return f"{self.po_number} - {self.supplier.name} ({self.get_status_display()})"    

class PurchaseOrderItem(models.Model):
    item_id = models.AutoField(primary_key=True)
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('Product', on_delete=models.PROTECT, related_name='po_items', limit_choices_to={'product_type': 'RAW'}, help_text="Only raw materials can be ordered via purchase orders.") 
    quantity_ordered = models.DecimalField(max_digits=14, decimal_places=4, validators=[MinValueValidator(Decimal('0.01'))])
    # Track physical units received when delivery arrives
    quantity_received = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'), validators=[MinValueValidator(Decimal('0.0000'))])
    price_per_unit = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'), validators=[MinValueValidator(Decimal('0.00'))], help_text="Negotiated cost per unit for this order.")

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity_ordered__gt=Decimal('0.0000')),
                name='poitem_qty_positive',
            ),
        ]

    @property
    def total_price(self):
        return self.quantity_ordered * self.price_per_unit

    def clean(self):
        # Validation Rule: You cannot buy a product from Supplier A if it's assigned to Supplier B
        if self.product_id and self.purchase_order_id and self.product.supplier and self.product.supplier != self.purchase_order.supplier:
            raise ValidationError({
                'product': f"This product is strictly supplied by '{self.product.supplier.name}'. "
                           f"You cannot order it under a PO to '{self.purchase_order.supplier.name}'."
            })
            
        if self.quantity_received is not None and self.quantity_ordered is not None and self.quantity_received > self.quantity_ordered:
            raise ValidationError({
                'quantity_received': "Quantity received cannot exceed quantity ordered."
            })

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)
        if self.purchase_order_id:
            self.purchase_order.update_delivery_status(save=True)

    def delete(self, *args, **kwargs):
        po = self.purchase_order
        super().delete(*args, **kwargs)
        if po and po.pk:
            po.update_delivery_status(save=True)

    def __str__(self):
        return f"{self.product.sku} ({self.quantity_ordered} {self.product.unit_of_measurement}) on {self.purchase_order.po_number}"       

class ProcurementOrder(models.Model):
    class Status(models.TextChoices):
        DELIVERED = 'DELIVERED', 'Delivered'
        PENDING = 'PENDING', 'Pending'
        CANCELLED = 'CANCELLED', 'Cancelled'

    ENTRY_TYPE_CHOICES = Status.choices
    procurement_order_id = models.AutoField(primary_key=True)
    purchase_order = models.ForeignKey('PurchaseOrder', on_delete=models.SET_NULL, null=True, blank=True, related_name='procurements', help_text="The source Purchase Order this delivery belongs to.")
    product = models.ForeignKey('Product', on_delete=models.PROTECT, related_name='procurement_order', limit_choices_to={'product_type': 'RAW'}, help_text="Only raw materials can be selected for procurement.")
    quantity = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'), validators=[MinValueValidator(Decimal('0.0000'))], help_text="Quantity ordered must be a positive amount greater than zero.")
    price_per_unit = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'), validators=[MinValueValidator(Decimal('0.00'))], help_text="Price per unit must be a positive amount greater than zero.")
    total_cost = models.DecimalField(max_digits=16, decimal_places=2, editable=False, blank=True, default=Decimal('0.00'), help_text="Total cost is automatically calculated based on quantity ordered and price per unit.")
    order_date = models.DateField(default=timezone.now, db_index=True)
    delivery_date = models.DateTimeField(null=True, blank=True, editable=False, help_text="Automatically captures when status changes to Delivered.")
    status = models.CharField(max_length=255, choices=Status.choices, default=Status.PENDING, db_index=True)   
    delivery_location = models.CharField(max_length=255, default='Main Warehouse')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='created_procurement_orders',
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='approved_procurement_orders',
    )

    class Meta:
        permissions = [
            ('can_approve_over_delivery', 'Can approve over-deliveries'),
        ]

    # Tracking changes for calculations
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._orig_quantity = self.quantity if self.pk else Decimal('0.00')
        self._orig_status = self.status if self.pk else None
        self._orig_po_id = self.purchase_order_id if self.pk else None
        self._orig_product_id = self.product_id if self.pk else None
        self._orig_location = self.delivery_location if self.pk else None
    
    @property
    def supplier(self):
        return self.purchase_order.supplier if self.purchase_order else None

    def clean(self):
        super().clean()
        if self.created_by_id and self.approved_by_id and self.created_by_id == self.approved_by_id:
            raise ValidationError({
                'approved_by': "Maker-checker violation: The user who created a Procurement Order cannot approve it."
            })
        if self.product and self.product.product_type == 'FINISHED':
            raise ValidationError({'product': 'Finished products are manufactured internally. Use a production order instead of a procurement order for finished products.'})
        
        if self.purchase_order and self.product:
            valid_product_ids = self.purchase_order.items.values_list('product_id', flat=True)

            if self.product.pk not in valid_product_ids:
                raise ValidationError({
                    'product': f"'{self.product.name}' is not listed on Purchase Order #{self.purchase_order.pk}. "
                               f"Please select a product included in this purchase order."
                })

    def save(self, *args, **kwargs):
        # Calculate total cost of this delivery
        if self.product and self.quantity:
            raw_cost = self.quantity * self.price_per_unit
            self.total_cost = raw_cost.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            self.total_cost = Decimal('0.00')

        if self.status != 'CANCELLED':
            if self.delivery_date and self.status != 'DELIVERED':
                self.status = 'DELIVERED'
            elif self.status == 'DELIVERED' and not self.delivery_date:
                self.delivery_date = timezone.now()

        self.full_clean()

        orig_delivered_qty = self._orig_quantity if (self._orig_status == 'DELIVERED') else Decimal('0.00')
        new_delivered_qty = self.quantity if (self.status == 'DELIVERED') else Decimal('0.00')
        qty_delta = new_delivered_qty - orig_delivered_qty

        with transaction.atomic():
            super().save(*args, **kwargs)

            # Adjust inventory stock and log transaction if delivered quantity changed
            if qty_delta != Decimal('0.00') and self.product:
                from core.services import stock
                target_location = self.delivery_location or 'Main Warehouse'
                supplier_name = self.supplier.name if self.supplier else "Unassigned Supplier"
                ref = f"PROC-{self.procurement_order_id}"
                if qty_delta > Decimal('0.00'):
                    stock.receive(
                        self.product,
                        target_location,
                        qty_delta,
                        self.price_per_unit,
                        reference=ref,
                        notes=f"Stock adjustment of +{qty_delta} units via Procurement Order #{self.procurement_order_id} from {supplier_name}.",
                        trigger_resume=True,
                    )
                else:
                    stock.deduct(
                        self.product,
                        target_location,
                        -qty_delta,
                        reference=ref,
                        movement='SUPPLIER_RETURN',
                        notes=f"Supplier return / cancellation of {qty_delta} units via Procurement Order #{self.procurement_order_id} from {supplier_name}.",
                    )

            # Sync linked PurchaseOrder(s) received quantities & status
            if self.purchase_order:
                self.purchase_order.sync_received_quantities()

            # If PO link was changed, re-sync the old PO as well
            if self._orig_po_id and self._orig_po_id != self.purchase_order_id:
                old_po = PurchaseOrder.objects.filter(pk=self._orig_po_id).first()
                if old_po:
                    old_po.sync_received_quantities()

            # Refresh tracked properties for instance reuse
            self._orig_quantity = self.quantity
            self._orig_status = self.status
            self._orig_po_id = self.purchase_order_id
            self._orig_product_id = self.product_id
            self._orig_location = self.delivery_location

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            po = self.purchase_order
            if self.status == 'DELIVERED' and self.product and self.quantity > Decimal('0.00'):
                from core.services import stock
                stock.deduct(
                    self.product,
                    self.delivery_location or 'Main Warehouse',
                    self.quantity,
                    reference=f"PROC-DEL-{self.procurement_order_id}",
                    movement='SUPPLIER_RETURN',
                    notes=f"Rollback of -{self.quantity} units due to deletion of Procurement Order #{self.procurement_order_id}.",
                )

            super().delete(*args, **kwargs)

            if po and po.pk:
                po.sync_received_quantities()

    def approve_over_delivery(self, approver, notes=''):
        from django.core.exceptions import PermissionDenied
        from core.services.logging_service import log_execution_event
        if not (approver and getattr(approver, 'is_authenticated', False) and approver.has_perm('core.can_approve_over_delivery')):
            raise PermissionDenied("User lacks 'core.can_approve_over_delivery' permission.")
        if self.created_by_id and self.created_by_id == approver.pk:
            raise ValidationError({
                'approved_by': "Maker-checker violation: The user who created a Procurement Order cannot approve it."
            })
        with transaction.atomic():
            self.approved_by = approver
            self.save()
            log_execution_event(
                process_type='OVER_DELIVERY_APPROVAL',
                message=f"Approved over-delivery on Procurement Order #{self.procurement_order_id}.",
                level='INFO',
                details={
                    'procurement_order_id': self.procurement_order_id,
                    'created_by_id': self.created_by_id,
                    'approved_by_id': approver.pk,
                    'notes': notes or '',
                },
                logged_by=approver,
            )
        return self

    def __str__(self):
        return f"PO #{self.procurement_order_id} - {self.product.name} ({self.status})"           
               
class Inventory(models.Model):
    Inventory_id = models.AutoField(primary_key=True) 
    product = models.ForeignKey('Product', on_delete=models.PROTECT, related_name='stock')   
    unit_cost = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'), validators=[MinValueValidator(Decimal('0.0000'))], help_text="Moving weighted average cost calculated from delivered procurements.")
    quantity_available = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'), db_index=True, validators=[MinValueValidator(Decimal('0.0000'))], help_text="Unreserved stock physically available for new production orders. Cannot drop below zero.")
    quantity_allocated = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'), validators=[MinValueValidator(Decimal('0.0000'))], help_text="Stock reserved for active Work Orders currently IN_PROGRESS.")
    location = models.CharField(max_length=255, default='Main Warehouse') 
    last_updated = models.DateTimeField(auto_now=True)

    @property
    def total_valuation(self):
        """Calculates total inventory valuation based on current moving average cost."""
        qty = self.quantity_available or Decimal('0.00')
        cost = self.unit_cost or Decimal('0.00')
        return (qty * cost).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    class Meta:
        # Prevents duplicate tracking entries for the exact same material in the exact same warehouse room
        unique_together = ('product', 'location')
        verbose_name_plural = "Inventory"
        permissions = [
            ('can_adjust_stock', 'Can adjust stock'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity_available__gte=Decimal('0.00')),
                name='inv_available_non_negative',
            ),
            models.CheckConstraint(
                condition=Q(quantity_allocated__gte=Decimal('0.0000')),
                name='inv_allocated_non_negative',
            ),
            models.CheckConstraint(
                condition=Q(unit_cost__gte=Decimal('0.00')),
                name='inv_unit_cost_non_negative',
            ),
        ]

    def __str__(self):
        return f"{self.product.sku} - {self.location}: {self.quantity_available} (Valued at ${self.total_valuation})"


class StockAdjustment(models.Model):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending Approval'
        APPROVED = 'APPROVED', 'Approved'
        REJECTED = 'REJECTED', 'Rejected'

    adjustment_id = models.AutoField(primary_key=True)
    product = models.ForeignKey('Product', on_delete=models.PROTECT, related_name='stock_adjustments')
    location = models.CharField(max_length=255, default='Main Warehouse')
    quantity_delta = models.DecimalField(max_digits=14, decimal_places=4)
    reason = models.CharField(max_length=255)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='created_stock_adjustments',
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='approved_stock_adjustments',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    approved_at = models.DateTimeField(null=True, blank=True)

    def clean(self):
        super().clean()
        if self.quantity_delta is not None and self.quantity_delta == Decimal('0.0000'):
            raise ValidationError({'quantity_delta': 'Stock adjustment delta cannot be zero.'})
        if self.created_by_id and self.approved_by_id and self.created_by_id == self.approved_by_id:
            raise ValidationError({
                'approved_by': 'Maker-checker violation: The creator of a stock adjustment cannot approve their own adjustment.'
            })
        if self.status == self.Status.APPROVED and not self.approved_by_id:
            raise ValidationError({
                'approved_by': 'An approved stock adjustment requires an authorizing approver.'
            })

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def approve(self, approver):
        from django.core.exceptions import PermissionDenied
        from core.services import stock
        from core.services.logging_service import log_execution_event

        if not (approver and getattr(approver, 'is_authenticated', False) and approver.has_perm('core.can_adjust_stock')):
            raise PermissionDenied("User lacks 'core.can_adjust_stock' permission to approve stock adjustments.")
        if self.status == self.Status.APPROVED:
            raise ValidationError("Stock adjustment has already been approved.")
        if self.created_by_id and self.created_by_id == approver.pk:
            raise ValidationError({
                'approved_by': 'Maker-checker violation: The creator of a stock adjustment cannot approve their own adjustment.'
            })

        with transaction.atomic():
            self.approved_by = approver
            self.approved_at = timezone.now()
            self.status = self.Status.APPROVED
            self.save()
            tx = stock.adjust(
                self.product,
                self.location,
                self.quantity_delta,
                reference=f"ADJ-{self.adjustment_id}",
                notes=self.reason,
                created_by=self.created_by,
                approved_by=approver,
            )
            log_execution_event(
                process_type='STOCK_ADJUSTMENT',
                message=(
                    f"Approved stock adjustment #{self.adjustment_id} ({self.quantity_delta} "
                    f"of {self.product.name} at {self.location})."
                ),
                level='INFO',
                details={
                    'adjustment_id': self.adjustment_id,
                    'product_id': self.product_id,
                    'location': self.location,
                    'quantity_delta': str(self.quantity_delta),
                    'created_by_id': self.created_by_id,
                    'approved_by_id': approver.pk,
                    'transaction_id': tx.transaction_id if tx else None,
                },
                logged_by=approver,
            )
        return self

    def __str__(self):
        return f"ADJ #{self.adjustment_id} - {self.product.name} ({self.quantity_delta}) [{self.status}]"
class StockTransaction(models.Model):
    TRANSACTION_TYPE_CHOICES = [
        ('RECEIPT', 'Goods Receipt (Supplier Purchase)'),
        ('SUPPLIER_RETURN', 'Supplier Return / Delivery Cancellation'),
        ('PRODUCTION_OUTPUT', 'Production Output (Finished Goods)'),
        ('PRODUCTION_CONSUMPTION', 'Material Consumption (BOM Use)'),
        ('SHIPMENT', 'Customer Shipment (Sales Order)'),
        ('ADJUSTMENT', 'Manual Stock Adjustment / Correction'),
    ]
    transaction_id = models.AutoField(primary_key=True)
    product = models.ForeignKey('Product', on_delete=models.CASCADE, related_name='stock_transactions')
    location = models.CharField(max_length=255, default='Main Warehouse', db_index=True)
    work_order = models.ForeignKey('WorkOrder', on_delete=models.SET_NULL, null=True, blank=True, related_name='stock_transactions')
    dispatch_record = models.ForeignKey('DispatchRecord', on_delete=models.SET_NULL, null=True, blank=True, related_name='stock_transactions')
    quantity = models.DecimalField(max_digits=14, decimal_places=4, help_text="Use positive numbers for stock additions, negative numbers for deductions.")
    transaction_type = models.CharField(max_length=30, choices=TRANSACTION_TYPE_CHOICES)
    reference = models.CharField(max_length=128, blank=True, default='', help_text="External or internal document reference.")
    # Generic references to link this transaction back to the system document that caused it
    notes = models.TextField(blank=True, help_text="Reason for adjustment, operator name, etc.")
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def work_order_code(self):
        """Returns the linked Work Order code or 'No WO' / None."""
        if self.work_order and self.work_order.work_order_code:
            return self.work_order.work_order_code
        elif self.work_order_id:
            return f"WO-{self.work_order_id}"
        return None

    def __str__(self):
        sign = "+" if self.quantity > 0 else ""
        formatted_date = self.created_at.strftime('%Y-%m-%d') if self.created_at else "Draft"
        sku = self.product.sku if self.product else "UNKNOWN_SKU"
        wo_part = f" | {self.work_order.work_order_code}" if (self.work_order and self.work_order.work_order_code) else (f" | WO-{self.work_order_id}" if self.work_order_id else " | No WO")
        
        return f"{sku} | {sign}{self.quantity} | {self.get_transaction_type_display()}{wo_part} | {formatted_date}"
class Employee(models.Model):
    employee_id = models.AutoField(primary_key=True) 
    employee_code = models.CharField(max_length=20, unique=True, editable=False, blank=True, null=True)   
    employee_name = models.CharField(max_length=255)
    role = models.CharField(max_length=255)
    phone_number = models.CharField(max_length=15, default='0000000000')
    email = models.EmailField(default='unknown@example.com', blank=True)   
    hourly_rate = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'), validators=[MinValueValidator(Decimal('0.00'))], help_text="Hourly rate must be a positive amount greater than zero.")

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.employee_code:
                self.employee_code = DocumentSequence.get_next_number(
                    'EMPLOYEE',
                    'EMP',
                    period_format='',
                    padding=4,
                )
            super().save(*args, **kwargs)
    def __str__(self):
        return f"{self.employee_code} - {self.employee_name} - ({self.role})"
    
class WorkOrderInstruction(models.Model):
    class Status(models.TextChoices):
        CANCELLED = 'CANCELLED', 'Cancelled'
        IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
        COMPLETED = 'COMPLETED', 'Completed'

    STATUS_CHOICES = Status.choices
    instruction_id = models.AutoField(primary_key=True)
    work_order = models.ForeignKey('WorkOrder', on_delete=models.CASCADE, related_name='instructions')
    product = models.ForeignKey('Product', on_delete=models.SET_NULL, null=True, blank=True)
    step_number = models.PositiveIntegerField(null=True, blank=True)
    step_name = models.CharField(max_length=255, null=True, blank=True)
    machine=models.CharField(max_length=255, blank=True, null=True, default='No machine assigned')
    instruction_text = models.TextField()    
    estimated_time_minutes = models.PositiveIntegerField(blank=True, null=True, default=0, validators=[MinValueValidator(0)])
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.IN_PROGRESS)
    

    class Meta:
        unique_together = ('work_order', 'step_number')
        ordering = ['step_number']

    def clean(self):
        super().clean()
        if self.work_order and self.work_order.status in ['DRAFT', 'AWAITING_RESOLUTION', 'ON_HOLD_SHORTAGE']:
                raise ValidationError({ 
                    'status': f"Instruction steps cannot be marked as COMPLETED while Work Order #{self.work_order.work_order_code or self.work_order.pk} is in '{self.work_order.status}' status. Start production first."
                })

    def save(self, *args, **kwargs):
        if self.work_order:
            conflict = False
            if self.step_number:
                conflict = WorkOrderInstruction.objects.filter(
                    work_order=self.work_order,
                    step_number=self.step_number
                ).exclude(pk=self.pk).exists()

            if not self.step_number or conflict:
                highest_step = WorkOrderInstruction.objects.filter(
                    work_order=self.work_order
                ).exclude(pk=self.pk).aggregate(models.Max('step_number'))['step_number__max']
                self.step_number = (highest_step or 0) + 1

        super().save(*args, **kwargs)
        # Pushes updates up to the parent WorkOrder after saving the step
        if self.work_order:
            self.work_order.recalculate_status()

# string representation of the instruction showing work order id, step number and first 50 characters of instruction text
    def __str__(self):
        text_preview = self.instruction_text[:50]
        snippet = f"{text_preview}..." if len(self.instruction_text) > 50 else text_preview
        return f"step {self.step_number}: {self.step_name} ({self.status})"     
class WorkOrder(models.Model):
    class Category(models.TextChoices):
        PRODUCTION = 'PRODUCTION', 'Production (Bulk Mixing)'
        PACKAGING = 'PACKAGING', 'Packaging'

    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        PENDING = 'PENDING', 'Pending'
        IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
        COMPLETED = 'COMPLETED', 'Completed'
        CANCELLED = 'CANCELLED', 'Cancelled'
        AWAITING_RESOLUTION = 'AWAITING_RESOLUTION', 'Awaiting Shortage Resolution'
        ON_HOLD_SHORTAGE = 'ON_HOLD_SHORTAGE', 'On Hold (Bulk Shortage)'

    CATEGORY_CHOICES = Category.choices
    STATUS_CHOICES = Status.choices
    work_order_id = models.AutoField(primary_key=True)
    work_order_code = models.CharField(max_length=20, unique=True, editable=False, blank=True, null=True)
    category = models.CharField(max_length=20, choices=Category.choices, editable=False, blank=True, null=True, help_text="Auto-assigned based on product type: INTERMEDIATE -> PRODUCTION, FINISHED -> PACKAGING.")
    bill_of_material = models.ForeignKey('BillOfMaterial', on_delete=models.PROTECT, blank=True, null=True, help_text="The snapshot version of the recipe locked in for this specific operational run.")
    parent_work_order = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='child_packaging_orders', help_text="The Stage 1 Bulk Intermediate work order required prior to running packaging operations.")
    product = models.ForeignKey('Product', on_delete=models.PROTECT, related_name='work_order', limit_choices_to={'product_type__in': ['FINISHED', 'INTERMEDIATE']})
    employee = models.ManyToManyField('Employee', related_name='assigned_work_order', help_text="Employees assigned to this work order.")
    quantity_produced = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True, validators=[MinValueValidator(Decimal('0.0000'))])
    actual_quantity_produced = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True, validators=[MinValueValidator(Decimal('0.0000'))], help_text="Actual physical quantity produced in this Run (saved to inventory upon work order completion).")
    scrap_quantity = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True, default=Decimal('0.0000'), validators=[MinValueValidator(Decimal('0.0000'))])
    scrap_reason = models.CharField(max_length=255, blank=True, default='')
    production_start_date = models.DateField(null=True, blank=True, db_index=True)
    production_end_date = models.DateTimeField(null=True, blank=True, editable=False, help_text="Automatically captured when work order status turns to Completed.")
    source_location = models.CharField(max_length=255, default='Main Warehouse', help_text="Warehouse location from which BOM materials are drawn and output is received.")
    is_inventory_updated = models.BooleanField(default=False, editable=False)    
    is_inventory_allocated = models.BooleanField(default=False, help_text="Flag indicating BOM expected stock has been reserved on IN_PROGRESS.")
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.DRAFT, db_index=True, help_text="State machine status of the work order run.")

    @property
    def id(self):
        """Alias property for primary key work_order_id."""
        return self.pk

    @property
    def order_code(self):
        """Alias property for work_order_code."""
        return self.work_order_code

    @property
    def target_quantity(self):
        """
        Resolves planned production batch target quantity STRICTLY from the linked ProductionOrder.
        If no ProductionOrder is linked, falls back to self.quantity_produced.
        Returns Decimal('0.00') if neither is available.
        """
        if self.pk:
            po = self.production_runs.first()
            if po and po.quantity and po.quantity > Decimal('0.00'):
                return po.quantity
        if self.quantity_produced and self.quantity_produced > Decimal('0.00'):
            return self.quantity_produced
        return Decimal('0.00')

    def complete_work_order(self):
        """Transitions WorkOrder to COMPLETED and syncs linked ProductionOrders."""
        with transaction.atomic():
            self.status = 'COMPLETED'
            super().save(update_fields=['status'])
            from .models import ProductionOrder
            for po in ProductionOrder.objects.filter(work_order=self):
                if po.status != 'COMPLETED':
                    po.status = 'COMPLETED'
                    po.save()
            self.process_inventory()
            self.sync_child_packaging_expectations()

    # automated state evaluation machine logic
    def recalculate_status(self):
        """Scans all child instructions to dynamically compute macro status."""
        if self.status in ['DRAFT', 'PENDING', 'AWAITING_RESOLUTION', 'ON_HOLD_SHORTAGE']:
            return

        instructions = self.instructions.all()
        if not instructions.exists():
            return
            
        total_steps = instructions.count()
        completed_steps = instructions.filter(status='COMPLETED').count()
        cancelled_steps = instructions.filter(status='CANCELLED').count()
        
        # State translation math rules
        if completed_steps == total_steps:
            new_status = 'COMPLETED'
        elif cancelled_steps == total_steps:
            new_status = 'CANCELLED'
        else:
            new_status = 'IN_PROGRESS'
            
        # Only issue a save request if an actual status boundary change occurs
        if self.status != new_status:
            old_status = self.status
            old_end_date = self.production_end_date
            try:
                with transaction.atomic():
                    self.status = new_status
                    update_fields = ['status']
                    if new_status == 'COMPLETED' and not self.production_end_date:
                        self.production_end_date = timezone.now()
                        update_fields.append('production_end_date')
                    super(WorkOrder, self).save(update_fields=update_fields)
                    if new_status == 'COMPLETED':
                        self.process_inventory()
                        from .models import ProductionOrder
                        for po in ProductionOrder.objects.filter(work_order=self):
                            if po.status != 'COMPLETED':
                                po.status = 'COMPLETED'
                                po.save()
                        self.sync_child_packaging_expectations()
            except Exception:
                self.status = old_status
                self.production_end_date = old_end_date
                raise

    def check_bulk_availability(self):
        """
        BULK SHORTAGE DETECTION ENGINE:
        Queries live intermediate warehouse inventory stock against required packaging BOM quantities
        and returns calculated shortfall metrics, available stock, required quantity, and maximum achievable units.
        """
        target_qty = self.target_quantity or Decimal('0.00')
        active_bom = self.bill_of_material or (self.product.boms.filter(is_active=True).first() if self.product else None)

        if not active_bom:
            return {
                'has_shortfall': False,
                'intermediate_product': None,
                'required_quantity': Decimal('0.00'),
                'available_stock': Decimal('0.00'),
                'shortfall': Decimal('0.00'),
                'max_achievable_units': target_qty
            }

        intermediate_item = active_bom.items.filter(component__product_type='INTERMEDIATE').first()
        if not intermediate_item:
            return {
                'has_shortfall': False,
                'intermediate_product': None,
                'required_quantity': Decimal('0.00'),
                'available_stock': Decimal('0.00'),
                'shortfall': Decimal('0.00'),
                'max_achievable_units': target_qty
            }

        intermediate_product = intermediate_item.component
        qty_req_per_unit = intermediate_item.quantity_required or Decimal('0.00')
        required_qty = (target_qty * qty_req_per_unit).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        from .models import Inventory
        target_location = self.source_location or 'Main Warehouse'
        available_stock = Inventory.objects.filter(
            product=intermediate_product,
            location=target_location,
        ).aggregate(total=Sum('quantity_available'))['total'] or Decimal('0.00')

        shortfall = max(Decimal('0.00'), required_qty - available_stock)
        has_shortfall = shortfall > Decimal('0.00')

        if qty_req_per_unit > Decimal('0.00'):
            max_achievable_units = (available_stock / qty_req_per_unit).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            max_achievable_units = target_qty

        return {
            'has_shortfall': has_shortfall,
            'intermediate_product': intermediate_product,
            'required_quantity': required_qty,
            'available_stock': available_stock,
            'shortfall': shortfall,
            'max_achievable_units': max_achievable_units
        }

    def resolve_bulk_shortage(self, action_choice, existing_bulk_wo_id=None, existing_wo_id=None):
        existing_bulk_wo_id = existing_bulk_wo_id or existing_wo_id
        """
        INTERACTIVE SHORTAGE RESOLUTION PATHWAYS:
        Executes resolution strategy inside an atomic transaction:
          - TOP_UP_BULK: Spawns supplemental bulk parent WorkOrder for missing shortfall,
                         links it as parent_work_order, creates linked ProductionOrder,
                         allocates raw ingredients, and sets packaging status to ON_HOLD_SHORTAGE.
          - DOWNSCALE_TARGET: Recalculates maximum achievable packaging units from available stock,
                               scales down quantity_produced, clears parent link, transitions to IN_PROGRESS,
                               and runs process_inventory().
          - HOLD_FOR_EXISTING: Attaches an active in-progress bulk order (by existing_bulk_wo_id) as
                                parent_work_order and sets status to ON_HOLD_SHORTAGE.

        CONCURRENCY HARDENING:
        - All branches re-evaluate bulk availability from locked inventory rows inside the
          atomic block to prevent TOCTOU races between check and mutation.
        """
        valid_choices = ['TOP_UP_BULK', 'DOWNSCALE_TARGET', 'HOLD_FOR_EXISTING']
        if action_choice not in valid_choices:
            raise ValidationError(f"Invalid resolution choice '{action_choice}'. Must be one of {valid_choices}.")

        current_status = self.status or ''
        if current_status not in ['DRAFT', 'AWAITING_RESOLUTION']:
            raise ValidationError(
                f"Cannot execute shortage resolution '{action_choice}': "
                f"Work Order #{self.work_order_code or self.pk} is currently in '{self.status}' status. "
                f"Resolution pathways can only be executed on orders in 'DRAFT' or 'AWAITING_RESOLUTION' status."
            )

        with transaction.atomic():
            # Re-evaluate bulk availability INSIDE the atomic block.
            # For DOWNSCALE_TARGET and TOP_UP_BULK, lock the intermediate inventory row
            # to get a consistent snapshot before acting on it.
            active_bom = self.bill_of_material or (self.product.boms.filter(is_active=True).first() if self.product else None)
            intermediate_item = active_bom.items.filter(component__product_type='INTERMEDIATE').first() if active_bom else None

            target_location = self.source_location or 'Main Warehouse'
            if intermediate_item:
                from core.services import stock
                locked_bulk_inv = stock.locked_inventory(intermediate_item.component, location=target_location)
                locked_available = locked_bulk_inv.quantity_available if locked_bulk_inv else Decimal('0.00')
            else:
                locked_bulk_inv = None
                locked_available = Decimal('0.00')

            # Recalculate metrics from the locked row
            metrics = self.check_bulk_availability()
            # Override available_stock with the locked value for consistency
            if intermediate_item:
                qty_req_per_unit = intermediate_item.quantity_required or Decimal('0.00')
                target_qty = self.target_quantity or Decimal('0.00')
                required_qty = (target_qty * qty_req_per_unit).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                metrics['available_stock'] = locked_available
                metrics['shortfall'] = max(Decimal('0.00'), required_qty - locked_available)
                metrics['has_shortfall'] = metrics['shortfall'] > Decimal('0.00')
                if qty_req_per_unit > Decimal('0.00'):
                    metrics['max_achievable_units'] = (locked_available / qty_req_per_unit).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                else:
                    metrics['max_achievable_units'] = target_qty

            if action_choice == 'TOP_UP_BULK':
                shortfall = metrics['shortfall']
                intermediate_product = metrics['intermediate_product']

                if not intermediate_product:
                    raise ValidationError("Cannot execute TOP_UP_BULK: No intermediate bulk component found in BOM.")

                if shortfall <= Decimal('0.00'):
                    self.status = 'IN_PROGRESS'
                    super().save(update_fields=['status'])
                    from .models import ProductionOrder
                    for po in ProductionOrder.objects.filter(work_order=self):
                        po.status = 'IN_PROGRESS'
                        po.save(update_fields=['status'])
                    self.process_inventory()
                    return self

                bulk_bom = intermediate_product.boms.filter(is_active=True).first()
                parent_wo = WorkOrder.objects.create(
                    product=intermediate_product,
                    bill_of_material=bulk_bom,
                    production_start_date=self.production_start_date or timezone.now().date(),
                    source_location=target_location,
                    status='IN_PROGRESS',
                    quantity_produced=shortfall
                )

                # Trigger Phase 1 stock allocation for the newly spawned bulk parent order
                parent_wo.process_inventory()

                # Also create linked ProductionOrder for parent bulk work order
                from .models import ProductionOrder
                ProductionOrder.objects.create(
                    product=intermediate_product,
                    work_order=parent_wo,
                    quantity=shortfall,
                    status='IN_PROGRESS',
                    notes=f"Auto-generated Top-Up Bulk run for child Packaging WorkOrder #{self.work_order_code or self.pk}."
                )

                self.parent_work_order = parent_wo
                self.status = 'ON_HOLD_SHORTAGE'
                super().save(update_fields=['parent_work_order', 'status'])

                for po in ProductionOrder.objects.filter(work_order=self):
                    po.status = 'ON_HOLD_SHORTAGE'
                    po.save(update_fields=['status'])

                print(f"[SHORTAGE RESOLUTION] Executed TOP_UP_BULK: Spawned parent Bulk WorkOrder #{parent_wo.pk} for {shortfall} units.", flush=True)

            elif action_choice == 'DOWNSCALE_TARGET':
                max_units = metrics['max_achievable_units']
                if max_units <= Decimal('0.00'):
                    raise ValidationError("Cannot execute DOWNSCALE_TARGET: Available bulk inventory is zero.")

                self.quantity_produced = max_units
                self.status = 'IN_PROGRESS'
                self.parent_work_order = None  # Detach parent link since we are running standalone with existing warehouse stock
                super().save(update_fields=['quantity_produced', 'status', 'parent_work_order'])

                from .models import ProductionOrder
                for po in ProductionOrder.objects.filter(work_order=self):
                    po.quantity = max_units
                    po.status = 'IN_PROGRESS'
                    po.save(update_fields=['quantity', 'status'])

                self.sync_material_lines()
                self.process_inventory()
                print(f"[SHORTAGE RESOLUTION] Executed DOWNSCALE_TARGET: Scaled batch quantity down to {max_units}.", flush=True)

            elif action_choice == 'HOLD_FOR_EXISTING':
                if existing_bulk_wo_id:
                    try:
                        existing_bulk_wo = WorkOrder.objects.get(pk=existing_bulk_wo_id)
                    except WorkOrder.DoesNotExist:
                        raise ValidationError(f"Cannot execute HOLD_FOR_EXISTING: Bulk WorkOrder #{existing_bulk_wo_id} does not exist.")
                    self.parent_work_order = existing_bulk_wo
                    self.status = 'ON_HOLD_SHORTAGE'
                    super().save(update_fields=['parent_work_order', 'status'])
                else:
                    self.status = 'ON_HOLD_SHORTAGE'
                    super().save(update_fields=['status'])

                from .models import ProductionOrder
                for po in ProductionOrder.objects.filter(work_order=self):
                    po.status = 'ON_HOLD_SHORTAGE'
                    po.save(update_fields=['status'])

                print(f"[SHORTAGE RESOLUTION] Executed HOLD_FOR_EXISTING: WorkOrder #{self.pk} placed on ON_HOLD_SHORTAGE.", flush=True)

        return self

    def clean(self):
        super().clean()
        errors = {}

        # Auto-assign category based on product classification
        if self.product:
            if self.product.product_type == 'INTERMEDIATE':
                self.category = 'PRODUCTION'
            elif self.product.product_type == 'FINISHED':
                self.category = 'PACKAGING'

        current_status = self.status or ''

        # Date validation (applies generally)
        if self.production_end_date and self.production_start_date:
            end_date = self.production_end_date.date() if isinstance(self.production_end_date, datetime) else self.production_end_date
            if end_date < self.production_start_date:
                errors['production_end_date'] = 'Production end date cannot be before production start date.'

        # Product classification validation (applies generally)
        if self.product and self.product.product_type not in ['FINISHED', 'INTERMEDIATE']:
            errors['product'] = 'Work orders can only be created for finished or intermediate products.'

        # STATUS GATES: IN_PROGRESS and COMPLETED require operational readiness checks
        if current_status in ['IN_PROGRESS', 'COMPLETED']:
            # 1. Target Quantity validation
            target_qty = self.target_quantity
            if target_qty is None or target_qty <= Decimal('0.00'):
                errors['target_quantity'] = "Target Quantity must be greater than 0 to start production."

            # 2. Production Start Date validation
            if not self.production_start_date:
                errors['production_start_date'] = "Please provide a Production Start Date before moving to IN_PROGRESS."

            # 3. Bill of Materials validation
            has_bom = bool(self.bill_of_material or (self.product and self.product.boms.filter(is_active=True).first()))
            if not has_bom:
                errors['bill_of_material'] = "Cannot start order: Assign an active Bill of Materials (BOM) for this product."

            # 4. Packaging Stage 2 parent bulk dependency validation
            is_packaging = (self.category == 'PACKAGING') or (self.product and self.product.product_type == 'FINISHED')
            if is_packaging and self.parent_work_order:
                parent_status = self.parent_work_order.status or ''
                if parent_status != 'COMPLETED':
                    errors['parent_work_order'] = (
                        f"Cannot start packaging: Linked parent bulk order #{self.parent_work_order.work_order_code} "
                        f"is currently '{self.parent_work_order.status}'. It must reach COMPLETED status first."
                    )

            # 5. Additional checks for COMPLETED status
            if current_status == 'COMPLETED':
                if self.pk:
                    incomplete_steps = self.instructions.exclude(status='COMPLETED').count()
                    if incomplete_steps > 0:
                        errors['__all__'] = f"Cannot complete Work Order. There are still {incomplete_steps} incomplete instruction step(s)."

                if not self.is_inventory_updated:
                    target_location = self.source_location or 'Main Warehouse'
                    for line in self.material_lines.all():
                        from .models import Inventory
                        inv_row = Inventory.objects.filter(
                            product=line.component,
                            location=target_location,
                        ).first()
                        total_on_hand = (
                            (inv_row.quantity_available or Decimal('0.00'))
                            + (inv_row.quantity_allocated or Decimal('0.0000'))
                        ) if inv_row else Decimal('0.00')

                        actual_used = line.quantity_actual or Decimal('0.00')
                        already_deducted = line.deducted_quantity or Decimal('0.00')
                        remaining_needed = max(Decimal('0.00'), actual_used - already_deducted)
                        if total_on_hand < remaining_needed:
                            errors['__all__'] = (
                                f"Cannot complete Work Order. Insufficient stock for raw material: {line.component.name}. "
                                f"Actual required: {actual_used}, Available in warehouse: {total_on_hand}."
                            )

        if errors:
            raise ValidationError(errors)

    def start_production(self):
        """
        EXPLICIT STATE TRANSITION WORKFLOW: PENDING / DRAFT / ON_HOLD_SHORTAGE -> IN_PROGRESS / AWAITING_RESOLUTION.
        Validates operational readiness, checks intermediate bulk material availability,
        and triggers hybrid stock allocation engine upon transition.

        CONCURRENCY HARDENING:
        - Bulk availability is checked inside the atomic block with locked inventory rows
          to eliminate TOCTOU race conditions between shortage detection and allocation.
        """
        current_status = self.status or ''
        if current_status not in ['PENDING', 'DRAFT', 'ON_HOLD_SHORTAGE', 'AWAITING_RESOLUTION', 'AWAITING_PROCUREMENT', 'READY_TO_START']:
            raise ValidationError(f"Cannot start production: Work order is already {self.status}.")

        # Check for granular raw material shortages in linked ProductionOrder(s)
        from .models import ProductionOrder
        for po in ProductionOrder.objects.filter(work_order=self):
            if po.has_unresolved_shortages or po.status in ['ON_HOLD_SHORTAGE', 'PARTIALLY_RESOLVED']:
                raise ValidationError(f"Cannot start production: Production order '{po.production_order_code or po.pk}' has unresolved raw material shortages. All component shortages must be resolved first.")

        # TWO-TIER PHYSICAL PROCUREMENT GATE:
        # Check that PO_DRAFTED / CHILD_WO_CREATED / HOLD_ACTIVE_RUN items have physically arrived in unallocated warehouse inventory
        target_location = self.source_location or 'Main Warehouse'
        for po in ProductionOrder.objects.filter(work_order=self):
            unverified_items = []
            for item in po.items.filter(resolution_status__in=['PO_DRAFTED', 'CHILD_WO_CREATED', 'HOLD_ACTIVE_RUN']):
                available_unallocated = Inventory.objects.filter(
                    product=item.raw_material,
                    location=target_location,
                ).aggregate(total=Sum('quantity_available'))['total'] or Decimal('0.00')
                if available_unallocated < item.planned_quantity:
                    unverified_items.append(
                        f"{item.raw_material.name} (Need: {item.planned_quantity:.2f}, Available Unallocated: {available_unallocated:.2f})"
                    )
            if unverified_items:
                raise ValidationError(
                    f"Cannot start production: Materials have been planned/drafted but goods have not "
                    f"been physically received in unallocated inventory for: {'; '.join(unverified_items)}. "
                    f"Receive the goods into warehouse inventory first, then retry."
                )

        # Temporarily evaluate status as IN_PROGRESS so clean() enforces operational gates
        old_status = self.status
        self.status = 'IN_PROGRESS'
        try:
            self.clean()
        except ValidationError:
            self.status = old_status
            raise

        # Reset status back to old_status prior to atomic reservation and state save
        self.status = old_status

        from core.services import stock
        try:
            with transaction.atomic():
                self.status = 'IN_PROGRESS'
                super().save(update_fields=['status'])
                for po in ProductionOrder.objects.filter(work_order=self):
                    po.lock_mrp_resolution(pathway_name='INITIAL_STOCK_ALLOCATION')
                    po.status = 'IN_PROGRESS'
                    po.save(update_fields=['is_mrp_resolved', 'resolution_applied', 'resolved_at', 'status'])
                self.process_inventory()
        except stock.InsufficientStock as exc:
            self.is_inventory_allocated = False
            if exc.product is not None and getattr(exc.product, 'product_type', None) == 'INTERMEDIATE':
                self.status = 'AWAITING_RESOLUTION'
                super().save(update_fields=['status'])
                ProductionOrder.objects.filter(work_order=self).update(status='ON_HOLD_SHORTAGE')
                return (False, "Bulk shortage detected. Moved to Awaiting Resolution.")

            self.status = 'ON_HOLD_SHORTAGE'
            super().save(update_fields=['status'])
            ProductionOrder.objects.filter(work_order=self).update(status='ON_HOLD_SHORTAGE')
            return (False, f"Material shortage detected ({exc}). Moved to On Hold (Shortage).")

        return (True, "Work order started successfully and stock allocated.")

    def process_inventory(self):
        """
        HYBRID INVENTORY ENGINE:
        Phase 1: Reserve stock (Allocations) when status moves to IN_PROGRESS.
                 Calculates allocated_qty = bom_item.quantity_required * target_qty
                 where target_qty comes STRICTLY AND ONLY from ProductionOrder.quantity.
                 Deducts allocated_qty from Inventory.quantity_available into Inventory.quantity_allocated.
        Phase 2: Deduct incremental actuals (Deltas) during production.
        Phase 3: Add finished goods & release remaining unconsumed allocations on COMPLETED.
        """
        # =====================================================================
        # SAFETY GUARD: Refresh flags from DB and early-exit if already done.
        # Prevents double-execution when multiple call sites trigger this
        # method within the same request cycle (e.g. ProductionOrder.save()
        # -> process_inventory() AND admin save_related() -> process_inventory()).
        # =====================================================================
        if self.pk:
            db_flags = WorkOrder.objects.filter(pk=self.pk).values_list(
                'is_inventory_allocated', 'is_inventory_updated'
            ).first()
            if db_flags:
                self.is_inventory_allocated, self.is_inventory_updated = db_flags

        current_status = self.status or ''

        # Early exit: nothing to do if already fully updated and not in a
        # state that requires incremental processing.
        if self.is_inventory_updated:
            print(f"\n[IDEMPOTENCY GUARD] Work Order ID: {self.pk} ({self.work_order_code}) — Stock reconciliation already completed (is_inventory_updated=True). Safely skipping redundant pass.", flush=True)
            return

        from .models import Inventory, StockTransaction
        target_qty = self.target_quantity
        linked_po = self.production_runs.first() if self.pk else None
        if target_qty > Decimal('0.00') and linked_po:
            target_source = f"Production Order #{linked_po.pk} ({linked_po.production_order_code or 'POC'})"
        else:
            target_source = "No linked Production Order (0.00 units)"

        print("\n==================================================", flush=True)
        print(f"[HYBRID INVENTORY ENGINE] Work Order ID: {self.pk} ({self.work_order_code}) | Status: '{current_status}'", flush=True)
        print(f"[LOG] Target Production Batch Quantity (STRICTLY FROM ProductionOrder.quantity): {target_qty} units (Source: {target_source})", flush=True)
        print(f"[LOG] Flags -> Allocated: {self.is_inventory_allocated} | Fully Updated: {self.is_inventory_updated}", flush=True)

        with transaction.atomic():
            # =========================================================================
            # PHASE 1: STOCK ALLOCATION (Runs once when status moves to IN_PROGRESS)
            #
            # CONCURRENCY HARDENING:
            # - Collects all BOM component product IDs and sorts them in ascending order
            #   to acquire exclusive row locks in a deterministic sequence, preventing
            #   database deadlocks when multiple WorkOrders allocate concurrently.
            # - Pre-flight gate inspects ALL locked rows before mutating any, ensuring
            #   either all allocations succeed atomically or none are applied.
            # =========================================================================
            if current_status == 'IN_PROGRESS' and not self.is_inventory_allocated and self.bill_of_material:
                print("--------------------------------------------------", flush=True)
                print("[PHASE 1: STOCK ALLOCATION RESERVATION START]", flush=True)

                # Step 1: Build allocation requirements map (component_id -> required_qty)
                bom_items = list(self.bill_of_material.items.select_related('component').all())
                allocation_plan = {}
                for item in bom_items:
                    per_unit_req = item.quantity_required or Decimal('0.00')
                    expected_allocated_qty = (per_unit_req * target_qty).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                    if expected_allocated_qty > Decimal('0.00'):
                        allocation_plan[item.component.pk] = {
                            'component': item.component,
                            'per_unit_req': per_unit_req,
                            'required_qty': expected_allocated_qty,
                        }

                if allocation_plan:
                    from core.services import stock
                    target_location = self.source_location or 'Main Warehouse'
                    wo_ref = self.work_order_code or f"WO-{self.pk}"

                    # Acquire exclusive row locks in deterministic ascending Inventory_id (pk) order
                    locked_inventories = stock.lock_inventories(
                        [p['component'] for p in allocation_plan.values()],
                        location=target_location,
                    )
                    ordered_locked_rows = sorted(locked_inventories.values(), key=lambda i: i.pk)

                    overridden_product_ids = set()
                    from .models import ProductionOrder
                    for po in ProductionOrder.objects.filter(work_order=self):
                        for item in po.items.filter(resolution_status='OVERRIDDEN'):
                            overridden_product_ids.add(item.raw_material_id)

                    # While holding all component locks, surface intermediate bulk shortages first
                    # so packaging runs consistently classify intermediate bulk shortfalls.
                    for inv in ordered_locked_rows:
                        comp_id = inv.product_id
                        if comp_id in overridden_product_ids:
                            continue
                        plan = allocation_plan[comp_id]
                        if plan['component'].product_type == 'INTERMEDIATE' and inv.quantity_available < plan['required_qty']:
                            raise stock.InsufficientStock(
                                f"Insufficient stock for '{plan['component'].name}' at {target_location}: "
                                f"Available={inv.quantity_available}, Required={plan['required_qty']}.",
                                product=plan['component'],
                                location=target_location,
                                required=plan['required_qty'],
                                available=inv.quantity_available,
                            )

                    allocated_components = []
                    for inv in ordered_locked_rows:
                        comp_id = inv.product_id
                        plan = allocation_plan[comp_id]
                        old_avail = inv.quantity_available
                        old_alloc = inv.quantity_allocated

                        alloc_qty = plan['required_qty']
                        if comp_id in overridden_product_ids:
                            alloc_qty = min(old_avail, plan['required_qty'])

                        updated_inv = stock.reserve(
                            plan['component'],
                            target_location,
                            alloc_qty,
                            reference=wo_ref,
                        )

                        print(f"   [OK] [RESERVED ALLOCATION] Component: '{plan['component'].name}'", flush=True)
                        print(f"      Allocated Quantity for Current Line: {plan['required_qty']} units (Formula: {plan['per_unit_req']} BOM Req/unit x {target_qty} Target Batch Qty)", flush=True)
                        print(f"      Inventory Shift -> Available: {old_avail} => {updated_inv.quantity_available} | Allocated: {old_alloc} => {updated_inv.quantity_allocated}", flush=True)

                        # Itemize other active Work Orders holding reservations for this component
                        prior_active_lines = WorkOrderMaterialLine.objects.filter(
                            component_id=comp_id,
                            work_order__status='IN_PROGRESS'
                        ).exclude(work_order=self).select_related('work_order')

                        competing_allocations = []
                        if prior_active_lines.exists():
                            print(f"      [ACTIVE WORK ORDERS HOLDING PRIOR ALLOCATIONS ({old_alloc} units)]:", flush=True)
                            for pal in prior_active_lines:
                                wo = pal.work_order
                                wo_code = wo.work_order_code or f"WO #{wo.pk}"
                                wo_alloc = float(pal.quantity_allocated or pal.quantity_expected or Decimal('0.00'))
                                wo_target = wo.target_quantity
                                target_str = f"Target Batch: {wo_target}" if wo_target is not None else "No Target"
                                print(f"         • {wo_code} (WO #{wo.pk}) -> holding {wo_alloc} units ({target_str})", flush=True)
                                competing_allocations.append({
                                    'order_code': wo_code,
                                    'held_qty': wo_alloc,
                                })

                        allocated_components.append({
                            'component_name': plan['component'].name,
                            'unit_req': float(plan['per_unit_req']),
                            'allocated_qty': float(alloc_qty),
                            'inventory_shift': {
                                'available': {'before': float(old_avail), 'after': float(updated_inv.quantity_available)},
                                'allocated': {'before': float(old_alloc), 'after': float(updated_inv.quantity_allocated)},
                            },
                            'competing_allocations': competing_allocations,
                        })

                    try:
                        from core.services.logging_service import log_execution_event
                        wo_code = self.work_order_code or f"WO #{self.pk}"
                        unique_competing_orders = {
                            ca['order_code']
                            for c in allocated_components
                            for ca in c['competing_allocations']
                        }
                        comp_summary_parts = [
                            f"{c['allocated_qty']:.2f} {c['component_name']}"
                            for c in allocated_components
                        ]
                        comp_summary_str = ", ".join(comp_summary_parts)
                        message = (
                            f"Phase 1 Stock Allocation Complete: Reserved {len(allocated_components)} component(s) "
                            f"for Work Order #{self.pk} ({wo_code}) target batch {float(target_qty):,.2f} units. "
                            f"Allocated: {comp_summary_str}. Active competing run(s): {len(unique_competing_orders)}."
                        )
                        details = {
                            'phase': 'PHASE_1_STOCK_ALLOCATION',
                            'work_order_id': self.pk,
                            'work_order_code': self.work_order_code,
                            'target_batch_quantity': float(target_qty),
                            'allocated_components': allocated_components,
                        }
                        log_execution_event(
                            process_type='STOCK_ALLOCATION',
                            level='SUCCESS',
                            event_title='Stock Allocation & Component Reservation',
                            message=message,
                            details=details,
                            work_order=self
                        )
                    except Exception as alloc_log_err:
                        print(f"[LOGGING WARNING] Phase 1 stock allocation log failed: {alloc_log_err}", flush=True)

                self.is_inventory_allocated = True
                super().save(update_fields=['is_inventory_allocated'])
                print("[SAFETY GATE] Flipped self.is_inventory_allocated = True", flush=True)

            # =========================================================================
            # PHASE 2: INCREMENTAL ACTUAL CONSUMPTION DEDUCTION
            # =========================================================================
            if current_status in ['IN_PROGRESS', 'COMPLETED'] and not self.is_inventory_updated:
                print("--------------------------------------------------", flush=True)
                print("[PHASE 2: INCREMENTAL ACTUAL CONSUMPTION DEDUCTION START]", flush=True)

                phase2_components = []
                phase2_total_planned = Decimal('0.00')
                phase2_total_actual = Decimal('0.00')
                phase2_net_delta = Decimal('0.00')
                phase2_has_overconsumption = False

                for line in self.material_lines.all():
                    actual_qty = line.quantity_actual or Decimal('0.00')
                    already_deducted = line.deducted_quantity or Decimal('0.00')
                    allocated_qty = line.quantity_allocated or line.quantity_expected or Decimal('0.00')
                    delta = actual_qty - already_deducted

                    phase2_total_planned += allocated_qty
                    phase2_total_actual += actual_qty

                    print(f"   Line '{line.component.name}': Allocated Qty={allocated_qty} | Actual Consumed={actual_qty} | Already Deducted={already_deducted} | Delta={delta}", flush=True)

                    if delta != Decimal('0.00'):
                        from core.services import stock
                        target_location = self.source_location or 'Main Warehouse'
                        wo_ref = self.work_order_code or f"WO-{self.pk}"

                        phase2_net_delta += delta
                        if actual_qty > allocated_qty:
                            phase2_has_overconsumption = True

                        raw_inv_before = stock.locked_inventory(line.component, target_location)
                        old_alloc = raw_inv_before.quantity_allocated
                        old_avail = raw_inv_before.quantity_available
                        notes = f"Stock change of {-delta} units for Work Order #{self.pk} ({line.component.name})"

                        if delta > Decimal('0.00'):
                            st = stock.consume_reserved(
                                line.component,
                                target_location,
                                delta,
                                reference=wo_ref,
                                work_order=self,
                                notes=notes,
                            )
                        else:
                            st = stock.adjust(
                                line.component,
                                target_location,
                                -delta,
                                reference=wo_ref,
                                work_order=self,
                                notes=notes,
                            )

                        raw_inv_after = Inventory.objects.get(pk=raw_inv_before.pk)
                        line.deducted_quantity = actual_qty
                        line.save(update_fields=['deducted_quantity'])

                        phase2_components.append({
                            'component_id': line.component_id,
                            'material_name': line.component.name,
                            'planned_allocated_qty': float(allocated_qty),
                            'actual_consumed_qty': float(actual_qty),
                            'delta_amount': float(delta),
                            'unit': line.component.unit_of_measurement or 'units',
                            'transaction_id': st.transaction_id,
                        })

                        print(f"      [OK] [DEDUCTED CONSUMPTION DELTA] Delta={delta} for '{line.component.name}'", flush=True)
                        print(f"         Inventory Updated -> Available: {old_avail} => {raw_inv_after.quantity_available} | Allocated: {old_alloc} => {raw_inv_after.quantity_allocated}", flush=True)

                if phase2_components:
                    try:
                        from core.services.logging_service import log_execution_event
                        level = 'WARNING' if phase2_has_overconsumption else 'INFO'
                        wo_code = self.work_order_code or f"WO #{self.pk}"
                        comp_count = len(phase2_components)
                        message = (
                            f"Phase 2 Material Consumption: Processed {comp_count} component(s) for Work Order #{self.pk} ({wo_code}). "
                            f"Planned: {phase2_total_planned:,.2f}, Actual: {phase2_total_actual:,.2f}, Net Delta: {phase2_net_delta:+,.2f} units."
                        )
                        details = {
                            'phase': 'PHASE_2_CONSUMPTION',
                            'work_order_id': self.pk,
                            'work_order_code': self.work_order_code,
                            'component_count': comp_count,
                            'total_planned': float(phase2_total_planned),
                            'total_actual': float(phase2_total_actual),
                            'net_delta': float(phase2_net_delta),
                            'has_overconsumption': phase2_has_overconsumption,
                            'components': phase2_components,
                        }
                        log_execution_event(
                            process_type='RECONCILIATION',
                            message=message,
                            level=level,
                            details=details,
                            work_order=self
                        )
                    except Exception as log_err:
                        print(f"[LOGGING WARNING] Phase 2 consumption log failed: {log_err}", flush=True)

            # =========================================================================
            # PHASE 3: FINAL RECONCILIATION & FINISHED GOODS OUTPUT (Runs on COMPLETED)
            # =========================================================================
            if current_status == 'COMPLETED' and not self.is_inventory_updated:
                print("--------------------------------------------------", flush=True)
                print("[PHASE 3: RECONCILIATION & FINISHED GOODS OUTPUT START]", flush=True)
                from core.services import ProductionReconciliationEngine
                ProductionReconciliationEngine.reconcile_work_order_completion(self)
                print("[SAFETY GATE] Reconciled stock and completed Phase 3 via ProductionReconciliationEngine", flush=True)

        print("[HYBRID INVENTORY ENGINE END]", flush=True)
        print("==================================================\n", flush=True)

    def sync_child_packaging_expectations(self):
        """
        DYNAMIC YIELD AUTO-SCALING & AUTO-RESUME:
        When a Stage 1 Bulk WorkOrder reaches COMPLETED status, synchronizes the actual bulk yield
        (self.actual_quantity_produced or self.quantity_produced) to all linked child Stage 2 packaging work order material lines 
        where component == self.product. Updates quantity_expected on each matching WorkOrderMaterialLine.
        Also re-checks and auto-resumes linked child packaging orders currently in ON_HOLD_SHORTAGE.
        """
        bulk_yield = (self.actual_quantity_produced if self.actual_quantity_produced is not None else self.quantity_produced) or Decimal('0.00')
        with transaction.atomic():
            child_orders = list(self.child_packaging_orders.all())
            if not child_orders:
                return

            synced_count = 0
            resumed_count = 0
            for child_wo in child_orders:
                mat_lines = child_wo.material_lines.filter(component=self.product)
                for line in mat_lines:
                    if line.quantity_expected != bulk_yield:
                        line.quantity_expected = bulk_yield
                        line.save(update_fields=['quantity_expected'])
                        # Synchronize corresponding MaterialVarianceRecord if exists
                        MaterialVarianceRecord.sync_from_material_line(line)
                        synced_count += 1

                # Auto-resume child packaging work order if it was on hold and now has sufficient stock!
                if child_wo.status == 'ON_HOLD_SHORTAGE':
                    child_avail = child_wo.check_bulk_availability()
                    if not child_avail.get('has_shortfall'):
                        child_wo.status = 'IN_PROGRESS'
                        child_wo.save(update_fields=['status'])
                        child_wo.process_inventory()
                        from .models import ProductionOrder
                        for child_po in ProductionOrder.objects.filter(work_order=child_wo):
                            child_po.status = 'IN_PROGRESS'
                            child_po.save(update_fields=['status'])
                        resumed_count += 1
                        print(f"[AUTO-RESUME] Child Packaging WorkOrder #{child_wo.pk} auto-resumed to IN_PROGRESS and stock allocated.", flush=True)

            if synced_count > 0 or resumed_count > 0:
                try:
                    from core.services.logging_service import log_execution_event
                    log_execution_event(
                        process_type='ORDER_SYNC',
                        message=f"Synced Stage 1 Bulk yield ({bulk_yield} units) to {len(child_orders)} child packaging order(s) (updated {synced_count} line(s), resumed {resumed_count}) for WorkOrder #{self.pk}.",
                        level='INFO',
                        details={
                            'parent_work_order_id': self.pk,
                            'bulk_yield': float(bulk_yield),
                            'product_id': self.product_id,
                            'child_order_count': len(child_orders),
                            'synced_lines_count': synced_count,
                            'resumed_orders_count': resumed_count,
                        },
                        work_order=self
                    )
                except Exception:
                    pass

    def sync_material_lines(self):
        """
        Ensures a WorkOrderMaterialLine exists for every BOM item in the selected BillOfMaterial.
        Does NOT alter existing lines' quantity_actual or auto-fill other lines!
        """
        if not self.bill_of_material:
            return

        for item in self.bill_of_material.items.all():
            target_qty = self.target_quantity
            expected_qty = (item.quantity_required * target_qty).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if target_qty else Decimal('0.00')
            line, created = WorkOrderMaterialLine.objects.get_or_create(
                work_order=self,
                component=item.component,
                defaults={
                    'quantity_actual': Decimal('0.00'),
                    'quantity_expected': expected_qty,
                }
            )
            if not created and expected_qty > Decimal('0.00') and line.quantity_expected != expected_qty:
                line.quantity_expected = expected_qty
                line.save(update_fields=['quantity_expected'])

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        print("\n==================================================", flush=True)
        print(f"[WORK ORDER SAVE START] ID: {self.pk} | Code: {self.work_order_code}", flush=True)

        with transaction.atomic():
            # AUTO-ASSIGN CATEGORY BASED ON PRODUCT CLASSIFICATION
            if self.product:
                if self.product.product_type == 'INTERMEDIATE':
                    self.category = 'PRODUCTION'
                elif self.product.product_type == 'FINISHED':
                    self.category = 'PACKAGING'

            # AUTO-GENERATE CODE & ASSIGN BOM
            if not self.work_order_code:
                self.work_order_code = DocumentSequence.get_next_number(
                    'WORK_ORDER',
                    'WOC',
                    period_format='',
                    padding=4,
                )
                print(f"[LOG] Generated new Work Order Code: {self.work_order_code}", flush=True)

            if not self.bill_of_material and self.product:
                active_bom = self.product.boms.filter(is_active=True).first()
                if active_bom:
                    self.bill_of_material = active_bom
                    print(f"[LOG] Auto-assigned Active BOM: {self.bill_of_material}", flush=True)

            current_status = self.status or ''
            is_completed = (current_status == 'COMPLETED')

            print(f"[LOG] Raw Status: '{self.status}' | Normalized: '{current_status}' | Is Completed: {is_completed}", flush=True)
            print(f"[LOG] Inventory Already Updated Flag: {self.is_inventory_updated}", flush=True)

            if is_completed and not self.production_end_date:
                self.production_end_date = timezone.now()

            # SAVE MAIN RECORD
            super().save(*args, **kwargs)
            print(f"[LOG] Main Work Order record saved to DB (PK: {self.pk})", flush=True)

            # INITIALIZE / SYNC MATERIAL LINES FROM BOM
            if self.bill_of_material:
                self.sync_material_lines()

            # AUTOMATED PRODUCTION ORDER QUANTITY AND STATUS SYNC
            # Set a transient flag so that ProductionOrder.save() does NOT cascade
            # back into process_inventory(). During admin saves, save_related() is
            # the canonical call site for process_inventory() after inlines commit.
            if self.pk:
                self._skip_po_inventory_sync = True
                from .models import ProductionOrder
                linked_pos = ProductionOrder.objects.filter(work_order=self)
                print(f"[PRODUCTION ORDER SYNC] Found {linked_pos.count()} linked Production Order(s).", flush=True)
                for po in linked_pos:
                    po_status = po.status or ''
                    update_fields = []
                    if is_completed and po_status != 'COMPLETED':
                        po.status = 'COMPLETED'
                        po.completed_at = timezone.now()
                        update_fields.extend(['status', 'completed_at'])
                    if self.quantity_produced and self.quantity_produced > Decimal('0.00') and po.quantity != self.quantity_produced:
                        po.quantity = self.quantity_produced
                        if 'quantity' not in update_fields:
                            update_fields.append('quantity')
                    if update_fields:
                        po.work_order = self  # Ensure PO references this in-memory instance with the flag
                        po._skip_wo_inventory_sync = True
                        po.save(update_fields=update_fields)
                        print(f"    Updated ProductionOrder #{po.pk} fields: {update_fields}.", flush=True)
                self._skip_po_inventory_sync = False

            # AUTO-GENERATE DEFAULT PROCESS INSTRUCTIONS IF NONE EXIST
            if self.pk and not self.instructions.exists():
                from .views import generate_work_order_instructions
                generate_work_order_instructions(self)

            # DYNAMIC YIELD AUTO-SCALING TRIGGER FOR PARENT BULK RUNS
            if is_completed and self.product and self.product.product_type == 'INTERMEDIATE':
                self.sync_child_packaging_expectations()

        print("[WORK ORDER SAVE END]", flush=True)
        print("==================================================\n", flush=True)
                
        
    class Meta:
        permissions = [
            ('can_start_production', 'Can start production on work orders'),
        ]

    def __str__(self):
        code = self.work_order_code or f"WOC-#{self.work_order_id}"
        prod_name = self.product.name if self.product else "No Product"
        return f"{code} — {prod_name}"


class BillOfMaterial(models.Model):
    bom_id = models.AutoField(primary_key=True)
    product = models.ForeignKey('Product', on_delete=models.CASCADE, related_name='boms', limit_choices_to={'product_type__in': ['FINISHED', 'INTERMEDIATE']}, help_text="Finished or Intermediate product this build recipe belongs to.")
    name = models.CharField(max_length=255, blank=True, help_text="name is auto-generated after the selected product if left blank.")
    is_active = models.BooleanField(default=True, help_text="Designates whether this is the active recipe used for live manufacturing runs.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Bill of Material"
        verbose_name_plural = "Bills of Materials"

    def clean(self):
        super().clean()
        # auto-generates a descriptive name if left blank!
        if not self.name and self.product_id:
            self.name = f"BOM - {self.product.name}"
        # Enforce that raw materials cannot have a BOM blueprint
        if self.product and self.product.product_type == 'RAW':
            raise ValidationError({
                'product': 'You cannot create a Bill of Materials for a raw material.'
            })

        # Safeguard: Ensure only ONE active BOM exists per product at any given time
        if self.is_active:
            qs = BillOfMaterial.objects.filter(product=self.product, is_active=True)
            if self.pk:
                qs = qs.exclude(pk=self.pk)
            if qs.exists():
                raise ValidationError({
                    'is_active': f"An active BOM already exists for '{self.product.name}'. Please deactivate the old BOM first."
                })
            
    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)        

    def __str__(self):
        return self.name or f"BOM #{self.bom_id} ({self.product.name})"

MAX_BOM_DEPTH = 10


def assert_no_cycle(parent_product_id, component_product_id, exclude_bom_item_id=None):
    """
    Full DAG DFS check (ARCH-02):
    1. Rejects direct and multi-hop circular dependencies when parent_product_id
       is reachable downstream from component_product_id across any BOM.
    2. Enforces MAX_BOM_DEPTH = 10 across downstream sub-assembly levels.
    """
    if parent_product_id is None or component_product_id is None:
        return
    if component_product_id == parent_product_id:
        raise ValidationError({'component': 'This component creates a circular BOM.'})

    # Cycle detection (exhaustive reachability with visited set)
    stack = [component_product_id]
    seen = set()
    while stack:
        current = stack.pop()
        if current == parent_product_id:
            raise ValidationError({'component': 'This component creates a circular BOM.'})
        if current in seen:
            continue
        seen.add(current)
        qs = BOMItem.objects.filter(bom__product_id=current)
        if exclude_bom_item_id:
            qs = qs.exclude(pk=exclude_bom_item_id)
        stack.extend(qs.values_list('component_id', flat=True))

    # Depth guard (parent -> component is depth 1; total depth must not exceed MAX_BOM_DEPTH)
    depth_stack = [(component_product_id, 1, {parent_product_id, component_product_id})]
    while depth_stack:
        current, depth, path = depth_stack.pop()
        if depth > MAX_BOM_DEPTH:
            raise ValidationError({
                'component': f"BOM nesting depth exceeds the maximum allowed limit of {MAX_BOM_DEPTH} levels."
            })
        qs = BOMItem.objects.filter(bom__product_id=current)
        if exclude_bom_item_id:
            qs = qs.exclude(pk=exclude_bom_item_id)
        for child_id in qs.values_list('component_id', flat=True):
            if child_id in path:
                raise ValidationError({'component': 'This component creates a circular BOM.'})
            depth_stack.append((child_id, depth + 1, path | {child_id}))


# The ingredient going into the recipe
class BOMItem(models.Model):
    bom_item_id = models.AutoField(primary_key=True)
    bom = models.ForeignKey('BillOfMaterial', on_delete=models.CASCADE, related_name='items') 
    component = models.ForeignKey('Product', on_delete=models.PROTECT, related_name='used_in_boms', limit_choices_to={'product_type__in': ['RAW', 'INTERMEDIATE']}, help_text="A raw material, retail item or intermediate sub-assembly required for production.")
    # Quantity required to manufacture exactly ONE unit of the parent product
    quantity_required = models.DecimalField(max_digits=14, decimal_places=4, validators=[MinValueValidator(Decimal('0.0001'))], help_text="The precise amount needed to create 1 unit of the parent product.")

    def clean(self):
        super().clean()
        parent_product_id = self.bom.product_id if self.bom_id else None
        if parent_product_id and self.component_id:
            assert_no_cycle(
                parent_product_id,
                self.component_id,
                exclude_bom_item_id=self.pk,
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.quantity_required}x {self.component.name} inside {self.bom}"
    
class WorkOrderMaterialLine(models.Model):
    work_order = models.ForeignKey('WorkOrder', on_delete=models.CASCADE, related_name='material_lines')
    component = models.ForeignKey('Product', on_delete=models.PROTECT, related_name='work_order_usages', limit_choices_to={'product_type__in': ['RAW', 'INTERMEDIATE']})
    quantity_expected = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'), validators=[MinValueValidator(Decimal('0.0000'))], help_text="Planned / expected component requirement for this line.")
    quantity_actual = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'), validators=[MinValueValidator(Decimal('0.0000'))], help_text="The actual physical quantity consumed during this run.")   
    deducted_quantity = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'), editable=False, help_text="Tracks quantity already deducted from inventory.")
    
    @property
    def quantity_deducted(self):
        """Alias property for deducted_quantity."""
        return self.deducted_quantity

    @quantity_deducted.setter
    def quantity_deducted(self, value):
        self.deducted_quantity = value

    @property
    def quantity_allocated(self):
        """
        Calculates planned quantity allocated for this material line based on BOM requirement
        multiplied by ProductionOrder target quantity.
        """
        if not self.work_order or not self.work_order.bill_of_material:
            return Decimal('0.00')

        bom_item = self.work_order.bill_of_material.items.filter(component=self.component).first()
        if not bom_item:
            return Decimal('0.00')

        target_qty = self.work_order.target_quantity
        return (bom_item.quantity_required * target_qty).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    class Meta:
        # Prevents adding the same raw material/component to the same work order twice
        unique_together = ('work_order', 'component')
        verbose_name = "Work Order Material Line"
        verbose_name_plural = "Work Order Material Lines"

    def clean(self):
        super().clean()
        if self.quantity_actual is not None and self.quantity_actual < Decimal('0.00'):
            raise ValidationError({
                'quantity_actual': "Actual quantity consumed cannot be a negative number."
            })

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        MaterialVarianceRecord.sync_from_material_line(self)

    def __str__(self):
        return f"{self.component.name} ({self.quantity_actual} consumed) for Work Order #{self.work_order.work_order_id}"

class MaterialVarianceRecord(models.Model):
    VARIANCE_CLASSIFICATION_CHOICES = [
        ('FAVOURABLE', 'Favourable (Material Efficiency / Saved)'),
        ('UNFAVOURABLE', 'Unfavourable (Waste / Over-consumption / Scrap)'),
        ('EXACT', 'Exact Match / Zero Variance'),
    ]

    variance_id = models.AutoField(primary_key=True)
    variance_code = models.CharField(max_length=20, unique=True, editable=False, blank=True, null=True, help_text="System-generated unique material variance code.")
    work_order_material_line = models.OneToOneField(
        'WorkOrderMaterialLine',
        on_delete=models.CASCADE,
        related_name='variance_record',
        null=True,
        blank=True,
        help_text="The work order material line this material variance originates from."
    )
    work_order = models.ForeignKey(
        'WorkOrder',
        on_delete=models.CASCADE,
        related_name='variance_records',
        null=True,
        blank=True,
        help_text="Parent Work Order."
    )
    product = models.ForeignKey(
        'Product',
        on_delete=models.PROTECT,
        related_name='variance_records',
        help_text="Component product associated with this variance record."
    )
    quantity_expected = models.DecimalField(
        max_digits=14, decimal_places=4, default=Decimal('0.0000'),
        help_text="Planned / allocated BOM quantity required for this production run."
    )
    quantity_actual = models.DecimalField(
        max_digits=14, decimal_places=4, default=Decimal('0.0000'),
        help_text="Actual physical quantity consumed during production."
    )
    quantity_variance = models.DecimalField(
        max_digits=14, decimal_places=4, default=Decimal('0.0000'),
        help_text="Quantity variance (quantity_actual - quantity_expected)."
    )
    unit_cost = models.DecimalField(
        max_digits=14, decimal_places=4, default=Decimal('0.0000'),
        help_text="Unit cost of component at time of variance calculation."
    )
    financial_impact = models.DecimalField(
        max_digits=16, decimal_places=2, default=Decimal('0.00'),
        help_text="Calculated financial impact (quantity_variance * unit_cost)."
    )
    variance_percentage = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal('0.00'),
        help_text="Percentage usage variance relative to expected."
    )
    efficiency_rate = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal('100.00'),
        help_text="Material utilization efficiency rate percentage."
    )
    variance_classification = models.CharField(
        max_length=20, choices=VARIANCE_CLASSIFICATION_CHOICES, default='EXACT', db_index=True
    )
    recorded_at = models.DateTimeField(auto_now=True, db_index=True)
    notes = models.TextField(blank=True, help_text="Audit notes or breakdown for this variance record.")

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.variance_code:
                self.variance_code = DocumentSequence.get_next_number(
                    'MATERIAL_VARIANCE',
                    'MVR',
                    period_format='',
                    padding=4,
                )
            super().save(*args, **kwargs)

    @classmethod
    def sync_from_material_line(cls, line):
        if not line or not line.pk:
            return None

        actual = line.quantity_actual or Decimal('0.00')

        expected = Decimal('0.00')
        if line.work_order and line.work_order.bill_of_material:
            bom_item = line.work_order.bill_of_material.items.filter(component=line.component).first()
            if bom_item:
                target_qty = line.work_order.target_quantity
                expected = (bom_item.quantity_required * target_qty).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        qty_var = (actual - expected).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        unit_cost = Decimal('0.00')
        if line.component:
            inv = line.component.stock.first()
            if inv and inv.unit_cost:
                unit_cost = inv.unit_cost

        cost_impact = (qty_var * unit_cost).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        if expected > Decimal('0.00'):
            pct = (qty_var / expected) * Decimal('100.00')
            pct = pct.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            pct = Decimal('0.00')

        if actual > Decimal('0.00'):
            eff = (expected / actual) * Decimal('100.00')
            eff = eff.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            eff = Decimal('100.00')

        if qty_var > Decimal('0.00'):
            v_class = 'UNFAVOURABLE'
        elif qty_var < Decimal('0.00'):
            v_class = 'FAVOURABLE'
        else:
            v_class = 'EXACT'

        rec, created = cls.objects.get_or_create(
            work_order_material_line=line,
            defaults={
                'work_order': line.work_order,
                'product': line.component,
                'quantity_expected': expected,
                'quantity_actual': actual,
                'quantity_variance': qty_var,
                'unit_cost': unit_cost,
                'financial_impact': cost_impact,
                'variance_percentage': pct,
                'efficiency_rate': eff,
                'variance_classification': v_class,
                'notes': f"Auto-calculated material variance for WO #{line.work_order_id} ({line.component.name})"
            }
        )

        if not created:
            rec.work_order = line.work_order
            rec.product = line.component
            rec.quantity_expected = expected
            rec.quantity_actual = actual
            rec.quantity_variance = qty_var
            rec.unit_cost = unit_cost
            rec.financial_impact = cost_impact
            rec.variance_percentage = pct
            rec.efficiency_rate = eff
            rec.variance_classification = v_class
            rec.notes = f"Auto-calculated material variance for WO #{line.work_order_id} ({line.component.name})"
            rec.save()

        return rec

    @property
    def production_run_type(self):
        """Returns the production run type (PRODUCTION or PACKAGING) from the linked Work Order."""
        if self.work_order and self.work_order.category:
            return self.work_order.category
        if self.work_order_material_line and self.work_order_material_line.work_order:
            return self.work_order_material_line.work_order.category
        return "UNKNOWN"

    def __str__(self):
        code = self.variance_code or f"MVR-{self.variance_id:04d}"
        sign = "+" if self.quantity_variance > 0 else ""
        run_type = self.production_run_type
        return f"{code} [{run_type}] — {self.product.name} ({sign}{self.quantity_variance:.2f} units, ${self.financial_impact:.2f})"

class ProductionOrder(models.Model):
    class Status(models.TextChoices):
        IN_PROGRESS = 'IN_PROGRESS', 'In Progress'
        ON_HOLD_SHORTAGE = 'ON_HOLD_SHORTAGE', 'On Hold (Stock Shortage)'
        PARTIALLY_RESOLVED = 'PARTIALLY_RESOLVED', 'Partially Resolved'
        AWAITING_PROCUREMENT = 'AWAITING_PROCUREMENT', 'Awaiting Procurement (POs Drafted)'
        READY_TO_START = 'READY_TO_START', 'Ready to Start (Stock Verified)'
        MRP_RESOLVED = 'MRP_RESOLVED', 'MRP Resolved / Ready'
        COMPLETED = 'COMPLETED', 'Completed'
        CANCELLED = 'CANCELLED', 'Cancelled'

    STATUS_CHOICES = Status.choices
    production_order_id = models.AutoField(primary_key=True)
    production_order_code = models.CharField(max_length=20, unique=True, editable=False, blank=True, null=True, help_text="System-generated unique production order code.")
    product = models.ForeignKey('Product', on_delete=models.PROTECT, related_name='production_runs', limit_choices_to={'product_type__in': ['FINISHED', 'INTERMEDIATE']})
    work_order = models.ForeignKey('WorkOrder', on_delete=models.SET_NULL, null=True, blank=True, related_name='production_runs', help_text="Linked Work Order blueprint for this production run. Optional — link a Work Order to sync recipe and material allocations.")
    employee = models.ManyToManyField('Employee', blank=True, related_name='production_runs', help_text="Employees assigned to this production run.")
    quantity = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'), validators=[MinValueValidator(Decimal('0.01'))], help_text="Quantity to be produced in this specific run.")
    unit_cost = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'), validators=[MinValueValidator(Decimal('0.0000'))], help_text="Manufacturing cost per unit for this specific batch.")
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.IN_PROGRESS, db_index=True)
    notes = models.TextField(blank=True, null=True, help_text="Any issues or notes during this production run.")

    is_mrp_resolved = models.BooleanField(default=False, help_text="Indicates whether the MRP shortage evaluation for this production run has been locked/resolved.")
    resolution_applied = models.CharField(max_length=64, blank=True, null=True, help_text="Pathway or strategy applied to resolve MRP shortages.")
    resolved_at = models.DateTimeField(blank=True, null=True, help_text="Timestamp when the MRP shortage resolution was locked.")

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when the production run was marked COMPLETED.")

    @property
    def has_unresolved_shortages(self):
        """Returns True if any item has UNRESOLVED shortage."""
        return self.items.filter(resolution_status='UNRESOLVED').exists()

    def update_mrp_resolution_state(self):
        """Aggregates child item resolution states to update macro ProductionOrder status."""
        current_status = self.status or ''
        old_is_mrp_resolved = self.is_mrp_resolved
        old_resolution_applied = self.resolution_applied

        if current_status in ['IN_PROGRESS', 'COMPLETED']:
            return

        if self.work_order and self.work_order.status in ['IN_PROGRESS', 'COMPLETED']:
            return

        items = self.items.all()
        if not items.exists():
            return

        unresolved_count = items.filter(resolution_status='UNRESOLVED').count()
        shortage_items = items.exclude(resolution_status='NO_SHORTAGE')
        shortage_count = shortage_items.count()
        if shortage_count == 0:
            self.status = 'MRP_RESOLVED'
            self.is_mrp_resolved = True
            self.resolution_applied = 'NO_SHORTAGES_DETECTED'
            self.resolved_at = timezone.now()
        elif unresolved_count == 0:
            # All shortage items have been resolved (PO_DRAFTED, OVERRIDDEN, DOWNSCALED, RESOLVED, CHILD_WO_CREATED, HOLD_ACTIVE_RUN)
            pending_procurement_count = items.filter(
                resolution_status__in=['PO_DRAFTED', 'CHILD_WO_CREATED', 'HOLD_ACTIVE_RUN']
            ).count()
            if pending_procurement_count > 0:
                # Check if all pending items currently have physical unallocated stock in inventory
                all_physically_satisfied = True
                for item in items.filter(resolution_status__in=['PO_DRAFTED', 'CHILD_WO_CREATED', 'HOLD_ACTIVE_RUN']):
                    available_unallocated = Inventory.objects.filter(
                        product=item.raw_material
                    ).aggregate(total=Sum('quantity_available'))['total'] or Decimal('0.00')
                    if available_unallocated < item.planned_quantity:
                        all_physically_satisfied = False
                        break
                if all_physically_satisfied:
                    self.status = 'READY_TO_START'
                    self.is_mrp_resolved = True
                    self.resolution_applied = 'GRANULAR_ALL_ITEMS_PLANNED_AND_STOCKED'
                    self.resolved_at = timezone.now()
                else:
                    self.status = 'AWAITING_PROCUREMENT'
                    self.is_mrp_resolved = False
                    self.resolution_applied = 'GRANULAR_ALL_ITEMS_PLANNED'
            else:
                self.status = 'MRP_RESOLVED'
                self.is_mrp_resolved = True
                self.resolution_applied = 'GRANULAR_MULTI_MATERIAL_RESOLVED'
                self.resolved_at = timezone.now()
        elif unresolved_count < shortage_count:
            self.status = 'PARTIALLY_RESOLVED'
            self.is_mrp_resolved = False
        else:
            self.status = 'ON_HOLD_SHORTAGE'
            self.is_mrp_resolved = False

        if self.pk:
            old_st = current_status
            state_changed = (
                (old_st != self.status) or
                (old_is_mrp_resolved != self.is_mrp_resolved) or
                (old_resolution_applied != self.resolution_applied)
            )
            ProductionOrder.objects.filter(pk=self.pk).update(
                status=self.status,
                is_mrp_resolved=self.is_mrp_resolved,
                resolution_applied=self.resolution_applied,
                resolved_at=self.resolved_at
            )
            if state_changed:
                try:
                    from core.services.logging_service import log_execution_event
                    log_execution_event(
                        process_type='ORDER_SYNC',
                        message=f"Production Order {self.production_order_code or self.pk} state updated: {old_st} -> {self.status} (Resolution: {self.resolution_applied or 'N/A'}).",
                        level='INFO',
                        details={
                            'production_order_id': self.pk,
                            'production_order_code': self.production_order_code,
                            'old_status': old_st,
                            'new_status': self.status,
                            'is_mrp_resolved': self.is_mrp_resolved,
                            'resolution_applied': self.resolution_applied,
                            'unresolved_count': unresolved_count,
                            'shortage_count': shortage_count,
                        },
                        production_order=self,
                        work_order=self.work_order
                    )
                except Exception:
                    pass

    def evaluate_mrp(self):
        """
        GRANULAR MRP SHORTAGE EVALUATION:
        Evaluates material requirements per BOM component and tracks independent shortages
        on ProductionOrderItem instances without corrupting existing resolution states.
        """
        current_status = self.status or ''
        if current_status in ['IN_PROGRESS', 'COMPLETED']:
            return

        if self.work_order and self.work_order.status in ['IN_PROGRESS', 'COMPLETED']:
            return

        target_qty = self.quantity or Decimal('0.00')
        if not target_qty and self.work_order and self.work_order.quantity_produced:
            target_qty = self.work_order.quantity_produced

        bom = None
        if self.work_order and self.work_order.bill_of_material:
            bom = self.work_order.bill_of_material
        elif self.product:
            bom = self.product.boms.filter(is_active=True).first()

        if not bom:
            return

        for item in bom.items.select_related('component'):
            component = item.component
            item_req = item.quantity_required or Decimal('0.00')
            total_needed = (item_req * target_qty).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

            total_available = Inventory.objects.filter(
                product=component
            ).aggregate(total=Sum('quantity_available'))['total'] or Decimal('0.00')

            po_item, _ = ProductionOrderItem.objects.get_or_create(
                production_order=self,
                raw_material=component,
                defaults={
                    'planned_quantity': total_needed,
                    'shortage_quantity': Decimal('0.00'),
                    'resolution_status': 'UNRESOLVED'
                }
            )

            po_item.planned_quantity = total_needed

            if total_available < total_needed:
                shortage = total_needed - total_available
                po_item.shortage_quantity = shortage
                if po_item.resolution_status not in ['PO_DRAFTED', 'OVERRIDDEN', 'DOWNSCALED', 'RESOLVED', 'CHILD_WO_CREATED', 'HOLD_ACTIVE_RUN']:
                    po_item.resolution_status = 'UNRESOLVED'
            else:
                po_item.shortage_quantity = Decimal('0.00')
                if po_item.resolution_status == 'UNRESOLVED':
                    po_item.resolution_status = 'NO_SHORTAGE'

            po_item.save()

        self.update_mrp_resolution_state()

    def lock_mrp_resolution(self, pathway_name: str = 'INITIAL_STOCK_ALLOCATION'):
        """Locks the MRP resolution state to prevent recalculation once production commences or pathway executes."""
        self.is_mrp_resolved = True
        self.resolution_applied = pathway_name
        self.resolved_at = timezone.now()
        if self.pk:
            ProductionOrder.objects.filter(pk=self.pk).update(
                is_mrp_resolved=True,
                resolution_applied=pathway_name,
                resolved_at=self.resolved_at
            )

    def complete_production(self):
        """
        Non-inventory completion hook for ProductionOrder.
        Inventory output receipts and AVCO updates occur exclusively via stock.receive()
        inside ProductionReconciliationEngine (FIN-05, ARCH-07).
        """
        if self.status != 'COMPLETED':
            return
        return

    def clean(self):
        super().clean()
        current_status = self.status or ''

        # PREVENT LINKING COMPLETED WORK ORDERS
        if self.work_order_id:
            try:
                wo = self.work_order
                if wo:
                    wo_status = wo.status or ''
                    is_new = self.pk is None
                    orig_wo_id = None
                    if not is_new and self.pk:
                        orig_wo_id = ProductionOrder.objects.filter(pk=self.pk).values_list('work_order_id', flat=True).first()

                    if (is_new or orig_wo_id != wo.pk) and wo_status == 'COMPLETED':
                        raise ValidationError({
                            'work_order': (
                                f"Work Order '{wo.work_order_code or wo.pk}' cannot be linked because it is already COMPLETED. "
                                f"Completed work orders cannot be linked to newly created or reassigned production orders "
                                f"to prevent status mismatch between Blueprint Live Specifications and the production order."
                            )
                        })
            except ObjectDoesNotExist:
                pass

        # PRE-RUN INVENTORY AVAILABILITY CHECK
        old_status = None
        if self.pk:
            old_status = ProductionOrder.objects.filter(pk=self.pk).values_list('status', flat=True).first()

        is_now_in_progress = (current_status == 'IN_PROGRESS')
        was_in_progress = (old_status in ['IN_PROGRESS', 'COMPLETED'])

        # Trigger stock pre-check when starting production run
        if is_now_in_progress and not was_in_progress and not self.is_mrp_resolved:
            target_qty = self.quantity or Decimal('0.00')

            if target_qty <= Decimal('0.00'):
                raise ValidationError({
                    'quantity': "Production Order target quantity must be greater than 0 before transitioning to IN_PROGRESS."
                })

            bom = None
            if self.work_order_id:
                try:
                    if self.work_order and self.work_order.bill_of_material:
                        bom = self.work_order.bill_of_material
                except ObjectDoesNotExist:
                    pass
            if not bom and self.product:
                bom = self.product.boms.filter(is_active=True).first()

            if bom:
                shortage_msgs = []
                for item in bom.items.all():
                    item_req = item.quantity_required or Decimal('0.00')
                    total_needed = item_req * target_qty

                    total_available = Inventory.objects.filter(
                        product=item.component
                    ).aggregate(
                        total=Sum('quantity_available')
                    )['total'] or Decimal('0.00')

                    if total_available < total_needed:
                        shortage = total_needed - total_available
                        shortage_msgs.append(f"{item.component.name} (Need: {total_needed:.2f}, Avail: {total_available:.2f}, Short: {shortage:.2f})")

                if shortage_msgs:
                    if self.status not in ['AWAITING_PROCUREMENT', 'PARTIALLY_RESOLVED']:
                        self.status = 'ON_HOLD_SHORTAGE'
                    shortage_note = f"[MRP SHORTAGE FLAGGED] Insufficient inventory: {'; '.join(shortage_msgs)}"
                    if not self.notes:
                        self.notes = shortage_note
                    elif shortage_note not in self.notes:
                        self.notes = f"{self.notes}\n{shortage_note}"

    def save(self, *args, **kwargs):
        is_new = self.pk is None

        old_status = None
        if not is_new and self.pk:
            old_status = ProductionOrder.objects.filter(pk=self.pk).values_list('status', flat=True).first()

        is_transitioning_to_completed = (old_status != 'COMPLETED' and self.status == 'COMPLETED')

        # Sets Timestamps based on status
        if self.status == 'COMPLETED':
            if not self.completed_at:
                self.completed_at = timezone.now()
        else:
            self.completed_at = None

        with transaction.atomic():
            if not self.production_order_code:
                self.production_order_code = DocumentSequence.get_next_number(
                    'PRODUCTION_ORDER',
                    'POC',
                    period_format='',
                    padding=4,
                )

            super().save(*args, **kwargs)

            # Assign M2M Employees (Requires self.pk to exist)
            if is_new and self.work_order_id:
                try:
                    wo = self.work_order
                    if wo and hasattr(wo, 'employee'):
                        self.employee.set(wo.employee.all())
                except ObjectDoesNotExist:
                    pass

            # Sync WorkOrder inventory processing from ProductionOrder target quantity.
            # GUARD: Only call process_inventory() when a ProductionOrder is saved
            # OUTSIDE the admin WorkOrder save flow. During admin saves, the
            # WorkOrderAdmin.save_related() method is the canonical call site and
            # handles process_inventory() after inlines are committed.
            # We detect the admin flow by checking for the _skip_po_inventory_sync
            # flag set by WorkOrder.save().
            if self.work_order_id and not getattr(self, '_skip_wo_inventory_sync', False):
                try:
                    wo = self.work_order
                    if wo and not getattr(wo, '_skip_po_inventory_sync', False):
                        wo.refresh_from_db()
                        wo.process_inventory()
                except ObjectDoesNotExist:
                    pass

            # Non-inventory completion logic (ensure this method does NOT update stock!)
            if is_transitioning_to_completed:
                self.complete_production()
                
    class Meta:
        permissions = [
            ('can_resolve_shortage', 'Can resolve MRP shortages'),
        ]

    def __str__(self):
        code = self.production_order_code or f"POC-{self.production_order_id:04d}"
        wo_code = "Unlinked (No WO)"
        if self.work_order_id:
            try:
                wo = self.work_order
                if wo:
                    wo_code = getattr(wo, 'work_order_code', f"WO-{self.work_order_id}")
            except ObjectDoesNotExist:
                wo_code = f"WO-{self.work_order_id}"
        return f"{code} ({self.get_status_display()}) - Blueprint: {wo_code}"            


class ProductionOrderItem(models.Model):
    class ResolutionStatus(models.TextChoices):
        NO_SHORTAGE = 'NO_SHORTAGE', 'No Shortage / In Stock'
        UNRESOLVED = 'UNRESOLVED', 'Unresolved Shortage'
        PO_DRAFTED = 'PO_DRAFTED', 'PO Drafted'
        OVERRIDDEN = 'OVERRIDDEN', 'Overridden / Authorized'
        DOWNSCALED = 'DOWNSCALED', 'Downscaled Batch Target'
        RESOLVED = 'RESOLVED', 'Resolved'
        CHILD_WO_CREATED = 'CHILD_WO_CREATED', 'Sub-Assembly Work Order Spawned'
        HOLD_ACTIVE_RUN = 'HOLD_ACTIVE_RUN', 'Held for Active Floor Run'

    RESOLUTION_STATUS_CHOICES = ResolutionStatus.choices

    item_id = models.AutoField(primary_key=True)
    production_order = models.ForeignKey('ProductionOrder', on_delete=models.CASCADE, related_name='items')
    raw_material = models.ForeignKey('Product', on_delete=models.PROTECT, related_name='production_order_items', limit_choices_to={'product_type__in': ['RAW', 'INTERMEDIATE']})
    planned_quantity = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'), validators=[MinValueValidator(Decimal('0.0000'))])
    shortage_quantity = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'), validators=[MinValueValidator(Decimal('0.0000'))])
    resolution_status = models.CharField(max_length=30, choices=ResolutionStatus.choices, default=ResolutionStatus.UNRESOLVED, db_index=True)
    linked_purchase_order = models.ForeignKey('PurchaseOrder', on_delete=models.SET_NULL, null=True, blank=True, related_name='mrp_resolved_items')
    resolution_notes = models.TextField(blank=True, null=True)
    resolved_by = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='mrp_resolved_items')
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('production_order', 'raw_material')
        verbose_name = "Production Order Item"
        verbose_name_plural = "Production Order Items"

    def resolve_with_po(self, purchase_order=None, notes=None):
        """
        Resolves item shortage by linking an auto-drafted Purchase Order.
        If purchase_order is not provided, automatically creates/finds a draft PO
        for the raw material's supplier (with graceful supplier fallback).
        """
        if not purchase_order:
            supplier = self.raw_material.supplier
            if not supplier:
                supplier = Supplier.objects.first()
                if not supplier:
                    supplier = Supplier.objects.create(name="Default Manufacturing Supplier", contact_info="procurement@factory.internal")
            
            po = PurchaseOrder.objects.filter(supplier=supplier, status='DRAFT').first()
            if not po:
                po = PurchaseOrder.objects.create(
                    supplier=supplier,
                    status='DRAFT',
                    notes=f"Auto-drafted by MRP Resolution Subsystem for Production Order #{self.production_order.pk} ({self.raw_material.name})."
                )
            
            po_item, created = PurchaseOrderItem.objects.get_or_create(
                purchase_order=po,
                product=self.raw_material,
                defaults={
                    'quantity_ordered': self.shortage_quantity,
                    'price_per_unit': Decimal('0.00')
                }
            )
            if not created:
                po_item.quantity_ordered += self.shortage_quantity
                po_item.save()
            purchase_order = po

        self.resolution_status = 'PO_DRAFTED'
        self.linked_purchase_order = purchase_order
        self.resolution_notes = notes or f"Auto-drafted Purchase Order #{purchase_order.po_number or purchase_order.pk} ({self.shortage_quantity} units)."
        self.resolved_at = timezone.now()
        self.save()
        self.production_order.update_mrp_resolution_state()
        return self

    def resolve_with_override(self, user=None, notes=""):
        """Resolves item shortage via supervisor / management authorization override."""
        self.resolution_status = 'OVERRIDDEN'
        self.resolved_by = user
        self.resolution_notes = notes or f"Shortage override authorized by {user.username if user else 'Supervisor'}."
        self.resolved_at = timezone.now()
        self.save()
        self.production_order.update_mrp_resolution_state()
        return self

    def resolve_with_downscale(self, max_producible_qty, user=None):
        """
        Resolves item shortage by scaling down batch targets to available stock levels.
        Updates parent ProductionOrder (and linked WorkOrder) target quantities and triggers re-evaluation.
        """
        max_qty = Decimal(str(max_producible_qty))
        self.resolution_status = 'DOWNSCALED'
        self.resolved_by = user
        self.resolution_notes = f"Downscaled production batch target to {max_qty} units."
        self.resolved_at = timezone.now()
        self.save()

        po = self.production_order
        po.quantity = max_qty
        if po.work_order:
            po.work_order.quantity_produced = max_qty
            po.work_order.save(update_fields=['quantity_produced'])
        po.save(update_fields=['quantity'])
        po.evaluate_mrp()
        return self

    def __str__(self):
        return f"{self.raw_material.name} (Planned: {self.planned_quantity}, Shortage: {self.shortage_quantity}) - {self.get_resolution_status_display()}"


class DocumentSequence(models.Model):
    MODEL_FIELD_MAP = {
        'SALES_ORDER': ('core', 'SalesOrder', 'order_number'),
        'SALES_INVOICE': ('core', 'SalesInvoice', 'invoice_number'),
        'CREDIT_NOTE': ('core', 'CreditNote', 'credit_note_number'),
        'FINANCE_ENTRY': ('core', 'FinanceEntry', 'entry_code'),
        'WORK_ORDER': ('core', 'WorkOrder', 'work_order_code'),
        'PRODUCTION_ORDER': ('core', 'ProductionOrder', 'production_order_code'),
        'SUPPLIER': ('core', 'Supplier', 'supplier_code'),
        'EMPLOYEE': ('core', 'Employee', 'employee_code'),
        'MATERIAL_VARIANCE': ('core', 'MaterialVarianceRecord', 'variance_code'),
        'DISPATCH_RECORD': ('core', 'DispatchRecord', 'dispatch_code'),
    }

    document_type = models.CharField(max_length=32, unique=True, help_text="Unique key for the document type (e.g. 'SALES_INVOICE', 'CREDIT_NOTE', 'SALES_ORDER').")
    prefix = models.CharField(max_length=16, help_text="Prefix used in generated codes (e.g. 'SINV', 'CN', 'SO').")
    last_sequence = models.PositiveIntegerField(default=0, help_text="Monotonically increasing sequence counter.")

    @classmethod
    def _resolve_model_field(cls, doc_type: str):
        if doc_type in cls.MODEL_FIELD_MAP:
            return cls.MODEL_FIELD_MAP[doc_type]
        if doc_type.startswith('WORK_ORDER_'):
            return ('core', 'WorkOrder', 'work_order_code')
        if doc_type.startswith('PURCHASE_ORDER'):
            return ('core', 'PurchaseOrder', 'po_number')
        if doc_type.startswith('PRODUCT'):
            return ('core', 'Product', 'sku')
        return None

    @classmethod
    def get_next_number(
        cls,
        doc_type: str,
        default_prefix: str,
        target_date=None,
        period_format: str = '%Y%m',
        padding: int = 4,
        override_prefix: str = None,
    ) -> str:
        """
        Savepoint-safe, row-locked sequential numbering (CON-01).
        Uses bulk_create(..., ignore_conflicts=True) followed by select_for_update()
        inside transaction.atomic() so concurrent callers never abort an outer
        PostgreSQL transaction even on an unseeded document_type.
        """
        with transaction.atomic():
            cls.objects.bulk_create(
                [cls(document_type=doc_type, prefix=default_prefix[:16], last_sequence=0)],
                ignore_conflicts=True,
            )
            seq_obj = cls.objects.select_for_update().get(document_type=doc_type)

            ref_date = target_date or timezone.now()
            period_part = ''
            if period_format:
                period_part = (
                    ref_date.strftime(period_format)
                    if hasattr(ref_date, 'strftime')
                    else timezone.now().strftime(period_format)
                )

            prefix = override_prefix or seq_obj.prefix or default_prefix
            model_info = cls._resolve_model_field(doc_type)

            while True:
                seq_obj.last_sequence += 1
                seq_part = f"{seq_obj.last_sequence:0{padding}d}"
                candidate = (
                    f"{prefix}-{period_part}-{seq_part}"
                    if period_part
                    else f"{prefix}-{seq_part}"
                )
                if model_info:
                    app_label, model_name, field_name = model_info
                    try:
                        model_cls = apps.get_model(app_label, model_name)
                        if model_cls and model_cls.objects.filter(**{field_name: candidate}).exists():
                            continue
                    except LookupError:
                        pass
                break

            seq_obj.save(update_fields=['last_sequence'])
            return candidate

    def __str__(self):
        return f"Sequence: {self.document_type} ({self.prefix}) - Last: {self.last_sequence}"

class Customer(models.Model):
    customer_id = models.AutoField(primary_key=True)    
    customer_name = models.CharField(max_length=255)
    contact_info = models.TextField()
    shipping_address = models.TextField()

    @property
    def invoices(self):
        return self.sales_invoices

    def __str__(self):
        return self.customer_name

class SalesOrder(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        APPROVED = 'APPROVED', 'Approved (Pending Fulfillment)'
        PARTIALLY_DISPATCHED = 'PARTIALLY_DISPATCHED', 'Partially Dispatched'
        COMPLETED = 'COMPLETED', 'Completed'
        CANCELLED = 'CANCELLED', 'Cancelled'

    class InvoicingPolicy(models.TextChoices):
        ORDER_BASED = 'ORDER_BASED', 'Invoice on Order Confirmation (Advance/Upfront)'
        DELIVERY_BASED = 'DELIVERY_BASED', 'Invoice on Goods Dispatch (Post-Shipment)'

    STATUS_CHOICES = Status.choices
    INVOICING_POLICY_CHOICES = InvoicingPolicy.choices
    
    order_number = models.CharField(max_length=50, unique=True, editable=False, blank=True)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT)
    invoicing_policy = models.CharField(
        max_length=20,
        choices=InvoicingPolicy.choices,
        default=InvoicingPolicy.ORDER_BASED,
        help_text="Controls whether invoices are generated upon order confirmation or upon physical dispatch."
    )
    status = models.CharField(max_length=25, choices=Status.choices, default=Status.DRAFT, editable=False, db_index=True, help_text="Automated state machine based on items and dispatch progress.")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    def update_status(self, save=True):
        """
        Recalculates and updates Sales Order status automatically based on items and dispatch progress:
        - If status is 'CANCELLED': preserve 'CANCELLED'.
        - If no items or total_ordered == 0: 'DRAFT'
        - If items exist and total_dispatched == 0: 'APPROVED'
        - If 0 < total_dispatched < total_ordered: 'PARTIALLY_DISPATCHED'
        - If total_dispatched >= total_ordered (> 0): 'COMPLETED'
        """
        if self.status == self.Status.CANCELLED:
            return self.status

        if not self.pk:
            return self.status

        items = list(self.items.all())
        if not items:
            new_status = self.Status.DRAFT
        else:
            total_ordered = sum(Decimal(str(item.quantity_ordered or 0)) for item in items)
            total_dispatched = sum(Decimal(str(item.quantity_dispatched or 0)) for item in items)

            if total_ordered <= Decimal('0.00'):
                new_status = self.Status.DRAFT
            elif total_dispatched <= Decimal('0.00'):
                new_status = self.Status.APPROVED
            elif total_dispatched < total_ordered:
                new_status = self.Status.PARTIALLY_DISPATCHED
            else:
                new_status = self.Status.COMPLETED

        if self.status != new_status:
            self.status = new_status
            if save:
                SalesOrder.objects.filter(pk=self.pk).update(status=new_status)
        return new_status

    def save(self, *args, **kwargs):
        with transaction.atomic():
            # Auto-generate order number atomically via DocumentSequence
            if not self.order_number:
                self.order_number = DocumentSequence.get_next_number('SALES_ORDER', 'SO')

            super().save(*args, **kwargs)

            if self.pk and self.status != self.Status.CANCELLED:
                self.update_status(save=True)

    def confirm_and_generate_invoice(self):
        """
        Confirms the Sales Order (transitions to 'APPROVED' if currently 'DRAFT')
        and generates an associated SalesInvoice with itemized lines if invoicing_policy is 'ORDER_BASED'.
        If 'DELIVERY_BASED', confirms the order without generating an upfront invoice.
        Idempotent: Re-calling on an already invoiced order returns the existing invoice without duplicate creations.
        """
        if self.status == self.Status.CANCELLED:
            raise ValidationError("Cannot confirm a cancelled Sales Order.")

        if not self.items.exists():
            raise ValidationError("Cannot confirm a Sales Order with no items.")

        with transaction.atomic():
            locked_so = SalesOrder.objects.select_for_update().get(pk=self.pk)

            # Idempotency Guard: Return existing active invoice if already created
            existing_invoice = locked_so.invoices.filter(
                status__in=['DRAFT', 'POSTED', 'PARTIALLY_PAID', 'PAID']
            ).first()
            if existing_invoice:
                if locked_so.status == self.Status.DRAFT:
                    locked_so.status = self.Status.APPROVED
                    SalesOrder.objects.filter(pk=locked_so.pk).update(status=self.Status.APPROVED)
                return existing_invoice

            if locked_so.status == self.Status.DRAFT:
                locked_so.status = self.Status.APPROVED
                SalesOrder.objects.filter(pk=locked_so.pk).update(status=self.Status.APPROVED)

            if locked_so.invoicing_policy == 'DELIVERY_BASED':
                return None

            invoice = SalesInvoice.objects.create(
                sales_order=locked_so,
                customer=locked_so.customer,
                invoice_date=timezone.now().date(),
                status='DRAFT'
            )

            for item in locked_so.items.all():
                unit_price = item.unit_price
                if (unit_price is None or unit_price == Decimal('0.00')) and item.product and item.product.selling_price:
                    unit_price = item.product.selling_price
                    item.unit_price = unit_price
                    item.save(update_fields=['unit_price'])

                line_subtotal = (item.quantity_ordered * (unit_price or Decimal('0.00'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                SalesInvoiceLine.objects.create(
                    invoice=invoice,
                    sales_order_item=item,
                    product=item.product,
                    quantity=item.quantity_ordered,
                    unit_price=unit_price or Decimal('0.00'),
                    tax_rate=Decimal('0.00'),
                    tax_amount=Decimal('0.00'),
                    subtotal=line_subtotal,
                    total_price=line_subtotal
                )

            invoice.recalculate_totals(save=True)
            invoice.transition('POSTED', save=True)

            # Auto-deduct available customer credit notes in FIFO order
            from .services import apply_customer_credit_notes_to_invoice
            apply_customer_credit_notes_to_invoice(invoice)

        return invoice

    class Meta:
        permissions = [
            ('can_confirm_sales_order', 'Can confirm sales orders and generate invoices'),
        ]

    def __str__(self):
        return f"{self.order_number} - {self.customer.customer_name} ({self.get_status_display()})"

class SalesOrderItem(models.Model):
    sales_order = models.ForeignKey(SalesOrder, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('Product', on_delete=models.PROTECT, limit_choices_to={'product_type__in': ['FINISHED', 'INTERMEDIATE']})  
    quantity_ordered = models.DecimalField(max_digits=14, decimal_places=4, validators=[MinValueValidator(Decimal('0.01'))])
    unit_price = models.DecimalField(
        max_digits=16,
        decimal_places=2,
        default=Decimal('0.00'),
        validators=[MinValueValidator(Decimal('0.00'))],
        help_text="Frozen transaction unit price at order creation. Does not mutate with catalog price updates."
    )
    quantity_dispatched = models.DecimalField(max_digits=14, decimal_places=4, default=Decimal('0.0000'))

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity_ordered__gt=Decimal('0.0000')),
                name='salesitem_qty_positive',
            ),
        ]

    @property
    def quantity(self):
        return self.quantity_ordered

    @property
    def total_price(self):
        qty = Decimal(str(self.quantity_ordered or '0.00'))
        price = Decimal(str(self.unit_price or '0.00'))
        return (qty * price).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    def update_dispatched_quantity(self):
        """Recalculates the exact sum of all related shipped/delivered dispatches from the ground truth."""
        total = self.dispatch_records.filter(status__in=['SHIPPED', 'DELIVERED']).aggregate(
            total_dispatched=Sum('quantity_dispatched')
        )['total_dispatched'] or Decimal('0.00')
        
        if self.quantity_dispatched != total:
            self.quantity_dispatched = total
            self.save(update_fields=['quantity_dispatched'])

    def save(self, *args, **kwargs):
        # Auto-freeze unit_price from catalog selling price on creation if not explicitly set
        if (self.unit_price == Decimal('0.00') or self.unit_price is None) and self.product and self.product.selling_price is not None:
            self.unit_price = self.product.selling_price

        self.full_clean()
        super().save(*args, **kwargs)
        if self.sales_order_id:
            self.sales_order.update_status(save=True)

    def delete(self, *args, **kwargs):
        so = self.sales_order
        super().delete(*args, **kwargs)
        if so and so.pk:
            so.update_status(save=True)

    def __str__(self):
        return f"Item: {self.product.name} ({self.quantity_dispatched}/{self.quantity_ordered} Dispatched @ ${self.unit_price})"

class DispatchRecord(models.Model):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending / Preparing'
        SHIPPED = 'SHIPPED', 'Shipped / In Transit'
        DELIVERED = 'DELIVERED', 'Delivered'
        CANCELLED = 'CANCELLED', 'Cancelled'

    STATUS_CHOICES = Status.choices
    dispatch_id = models.AutoField(primary_key=True)  
    dispatch_code = models.CharField(max_length=30, unique=True, editable=False, blank=True, null=True, help_text="System-generated unique dispatch code (e.g. DISP-0001).")
    customer = models.ForeignKey('Customer', on_delete=models.PROTECT, related_name='dispatch_records', null=True, blank=True, help_text="Customer receiving this dispatch (must match Sales Order customer).")
    sales_order_item = models.ForeignKey('SalesOrderItem', on_delete=models.PROTECT, related_name='dispatch_records', limit_choices_to={'sales_order__status__in': ['DRAFT', 'APPROVED', 'PARTIALLY_DISPATCHED']}, help_text="Only active, non-completed sales order items can be selected for dispatch.")
    product = models.ForeignKey('Product', on_delete=models.PROTECT, related_name='dispatches', limit_choices_to={'product_type': 'FINISHED'}, help_text="Only finished goods can be selected for dispatch.")  
    quantity_dispatched = models.DecimalField(max_digits=14, decimal_places=4)
    dispatch_date = models.DateField(default=timezone.now, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    source_location = models.CharField(max_length=255, default='Main Warehouse', help_text="Warehouse location from which finished goods are dispatched.")
    delivery_date = models.DateField(blank=True, null=True, editable=False)
    is_stock_deducted = models.BooleanField(default=False, editable=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._orig_quantity = self.quantity_dispatched if self.pk else Decimal('0.00')
        self._orig_status = self.status if self.pk else None
    
    def clean(self):
        super().clean()

        if self.sales_order_item:
            so = self.sales_order_item.sales_order
            expected_product = self.sales_order_item.product

            if so:
                # 1. Disallow dispatching to completed or cancelled sales orders for new dispatches
                if not self.pk and so.status in ['COMPLETED', 'CANCELLED']:
                    raise ValidationError({
                        'sales_order_item': f"Cannot create dispatch for Sales Order #{so.order_number} because it has already been {so.get_status_display()}."
                    })

                # 2. Prevent adding a customer that does not match the sales order customer
                if self.customer and self.customer != so.customer:
                    raise ValidationError({
                        'customer': f"Customer '{self.customer.customer_name}' does not match Customer '{so.customer.customer_name}' assigned to Sales Order #{so.order_number}."
                    })

            # 3. Prevent adding a product that does not match the sales order item product & suggest matching product
            if self.product and expected_product and self.product != expected_product:
                raise ValidationError({
                    'product': f"Product Mismatch: The selected product '{self.product.name}' (SKU: {self.product.sku}) "
                               f"does not match the product in Sales Order #{so.order_number if so else ''}. "
                               f"Suggested matching product: '{expected_product.name}' (SKU: {expected_product.sku})."
                })
        
        if not self.product or not self.quantity_dispatched or not self.sales_order_item:
            return

        was_deducted_before = self._orig_status in ['SHIPPED', 'DELIVERED']
        is_deducting_now = self.status in ['SHIPPED', 'DELIVERED']
        
        if is_deducting_now:
            if was_deducted_before:
                diff = self.quantity_dispatched - self._orig_quantity
            else:
                diff = self.quantity_dispatched
            
            if diff > Decimal('0.00') and self.product:
                target_location = self.source_location or 'Main Warehouse'
                inventory = Inventory.objects.filter(product=self.product, location=target_location).first()
                current_available = inventory.quantity_available if inventory else Decimal('0.00')
                
                if diff > current_available:
                    raise ValidationError({
                        'quantity_dispatched': f"Insufficient stock available! You requested {self.quantity_dispatched} "
                                               f"(Net addition of +{diff}), but only {current_available} units of "
                                               f"'{self.product.name}' are currently available in inventory."
                    })

    def save(self, *args, **kwargs):
        # Auto-populate customer from Sales Order if missing
        if self.sales_order_item and self.sales_order_item.sales_order and not self.customer:
            self.customer = self.sales_order_item.sales_order.customer

        # Auto-populate product from Sales Order Item if missing
        if self.sales_order_item and self.sales_order_item.product and not self.product:
            self.product = self.sales_order_item.product

        # Status Automation & Stock Deductions
        was_deducted_before = self._orig_status in ['SHIPPED', 'DELIVERED']
        is_deducting_now = self.status in ['SHIPPED', 'DELIVERED']

        becoming_deducted = is_deducting_now and not was_deducted_before
        leaving_deducted = not is_deducting_now and was_deducted_before
        quantity_changed = is_deducting_now and was_deducted_before and (self.quantity_dispatched != self._orig_quantity)

        if is_deducting_now:
            self.is_stock_deducted = True
            if self.status == self.Status.DELIVERED and not self.delivery_date:
                self.delivery_date = timezone.now().date()
            elif self.status != self.Status.DELIVERED:
                self.delivery_date = None
        else:
            self.is_stock_deducted = False
            self.delivery_date = None

        self.full_clean()

        with transaction.atomic():
            if not self.dispatch_code:
                self.dispatch_code = DocumentSequence.get_next_number(
                    'DISPATCH_RECORD',
                    'DISP',
                    period_format='',
                    padding=4,
                )

            super().save(*args, **kwargs)

            if becoming_deducted:
                self._apply_stock_change(self.quantity_dispatched)
            elif leaving_deducted:
                self._apply_stock_change(-self._orig_quantity)
            elif quantity_changed:
                diff = self.quantity_dispatched - self._orig_quantity
                self._apply_stock_change(diff)

            self._sync_parent_order_status()

            # Delivery-Based Invoicing on Dispatch Fulfillment
            if is_deducting_now and self.sales_order_item and self.sales_order_item.sales_order:
                so = self.sales_order_item.sales_order
                if so.invoicing_policy == 'DELIVERY_BASED':
                    existing_inv = SalesInvoice.objects.filter(dispatch=self).first()
                    if not existing_inv:
                        invoice = SalesInvoice.objects.create(
                            sales_order=so,
                            dispatch=self,
                            customer=self.customer or so.customer,
                            invoice_date=timezone.now().date(),
                            status='DRAFT'
                        )
                        SalesInvoiceLine.objects.create(
                            invoice=invoice,
                            sales_order_item=self.sales_order_item,
                            product=self.product,
                            quantity=self.quantity_dispatched,
                            unit_price=self.sales_order_item.unit_price,
                            tax_rate=Decimal('0.00'),
                            tax_amount=Decimal('0.00'),
                            subtotal=self.quantity_dispatched * self.sales_order_item.unit_price,
                            total_price=self.quantity_dispatched * self.sales_order_item.unit_price
                        )
                        invoice.recalculate_totals(save=True)
                        invoice.transition('POSTED', save=True)

                        # Auto-deduct available customer credit notes in FIFO order
                        from .services import apply_customer_credit_notes_to_invoice
                        apply_customer_credit_notes_to_invoice(invoice)

            # Refresh original tracked values for instance reuse
            self._orig_quantity = self.quantity_dispatched
            self._orig_status = self.status

    def _apply_stock_change(self, qty_to_deduct):
        """
        Deducts (or restores) stock in Inventory for this dispatch record's product
        via the central stock service and records a StockTransaction entry.
        """
        qty = Decimal(str(qty_to_deduct))
        if qty == Decimal('0.00'):
            return

        from core.services import stock
        target_location = self.source_location or 'Main Warehouse'
        ref = self.dispatch_code or f"DISP-{self.dispatch_id}"
        notes = f"Stock adjustment of {-qty} units via Dispatch #{ref}"

        if qty > Decimal('0.00'):
            stock.dispatch(
                self.product,
                target_location,
                qty,
                reference=ref,
                dispatch_record=self,
                notes=notes,
            )
        else:
            stock.return_to_stock(
                self.product,
                target_location,
                -qty,
                reference=ref,
                movement='SHIPMENT',
                dispatch_record=self,
                notes=notes,
            )

    def _sync_parent_order_status(self):
        total_shipped = DispatchRecord.objects.filter(
            sales_order_item=self.sales_order_item,
            status__in=['SHIPPED', 'DELIVERED']
        ).aggregate(total=Sum('quantity_dispatched'))['total'] or Decimal('0.00')
        
        sales_order_item = self.sales_order_item
        sales_order_item.quantity_dispatched = total_shipped
        sales_order_item.save(update_fields=['quantity_dispatched'])

        if sales_order_item.sales_order:
            sales_order_item.sales_order.update_status(save=True)

    def delete(self, *args, **kwargs):
        # Capture the item reference before deleting the row
        with transaction.atomic():
            if self.is_stock_deducted:
                self._apply_stock_change(-self.quantity_dispatched)
            parent_item = self.sales_order_item
            super().delete(*args, **kwargs)
            
            # Re-sync parent order item and order status after deletion
            if parent_item:
                parent_item.update_dispatched_quantity()
                if parent_item.sales_order:
                    parent_item.sales_order.update_status(save=True)
        
    def __str__(self):
        code = self.dispatch_code or f"DISP-{self.dispatch_id:04d}"
        status_str = f" [{self.get_status_display()}]"
        date_str = f" delivered {self.delivery_date}" if self.delivery_date else ""
        return f"{code}{status_str} — {self.quantity_dispatched}x {self.product.name}{date_str}"

class SalesInvoice(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        POSTED = 'POSTED', 'Posted/Issued'
        PARTIALLY_PAID = 'PARTIALLY_PAID', 'Partially Paid'
        PAID = 'PAID', 'Paid'
        CREDITED = 'CREDITED', 'Credited'
        CANCELLED = 'CANCELLED', 'Cancelled'

    STATUS_CHOICES = Status.choices
    ALLOWED_TRANSITIONS = {
        'DRAFT': {'POSTED', 'CANCELLED'},
        'POSTED': {'PARTIALLY_PAID', 'PAID', 'CREDITED', 'CANCELLED'},
        'PARTIALLY_PAID': {'PAID', 'CREDITED'},
        'PAID': {'CREDITED'},
        'CREDITED': set(),
        'CANCELLED': set(),
    }
    invoice_id = models.AutoField(primary_key=True)
    invoice_number = models.CharField(max_length=255, unique=True, editable=False, blank=True, help_text="Unique identifier for the invoice. Auto-generated.")
    sales_order = models.ForeignKey(SalesOrder, on_delete=models.PROTECT, null=True, blank=True, related_name='invoices', help_text="Originating sales order.")
    customer = models.ForeignKey('Customer', on_delete=models.PROTECT, null=True, blank=True, related_name='sales_invoices')
    dispatch = models.ForeignKey('DispatchRecord', on_delete=models.PROTECT, null=True, blank=True, related_name='sales_invoices')
    invoice_date = models.DateField(default=timezone.now, db_index=True)
    due_date = models.DateField(null=True, blank=True, help_text="Payment due date.")
    subtotal = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'), help_text="Net invoice amount before taxes.")
    tax_amount = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'), help_text="Total tax assessed on this invoice.")
    total_amount = models.DecimalField(max_digits=16, decimal_places=2, editable=False, default=Decimal('0.00'), help_text="Grand total (Subtotal + Tax).")
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.DRAFT, db_index=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._orig_status = self.status if self.pk else None
        self._orig_subtotal = self.subtotal if self.pk else None
        self._orig_tax_amount = self.tax_amount if self.pk else None
        self._orig_total_amount = self.total_amount if self.pk else None

    def _sync_orig_state(self):
        self._orig_status = self.status
        self._orig_subtotal = self.subtotal
        self._orig_tax_amount = self.tax_amount
        self._orig_total_amount = self.total_amount

    def refresh_from_db(self, *args, **kwargs):
        super().refresh_from_db(*args, **kwargs)
        self._sync_orig_state()

    def _validate_state_and_immutability(self):
        if self.pk and not self._state.adding:
            row = (
                SalesInvoice.objects.filter(pk=self.pk)
                .values('status', 'subtotal', 'tax_amount', 'total_amount')
                .first()
            )
            if row:
                orig_status = row['status']
                orig_subtotal = row['subtotal']
                orig_tax_amount = row['tax_amount']
                orig_total_amount = row['total_amount']
            else:
                orig_status = self._orig_status
                orig_subtotal = self._orig_subtotal
                orig_tax_amount = self._orig_tax_amount
                orig_total_amount = self._orig_total_amount

            if orig_status is not None:
                if self.status != orig_status:
                    allowed = self.ALLOWED_TRANSITIONS.get(orig_status, set())
                    if self.status not in allowed:
                        raise ValidationError({
                            'status': f"Invalid invoice status transition from '{orig_status}' to '{self.status}'."
                        })
                    if self.status == 'CANCELLED' and self.total_paid > Decimal('0.00'):
                        raise ValidationError({
                            'status': "Cannot cancel an invoice that has recorded payments. Issue a Credit Note instead."
                        })

                if orig_status != 'DRAFT':
                    cur_subtotal = (
                        Decimal(str(self.subtotal)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        if self.subtotal is not None else None
                    )
                    cur_tax = (
                        Decimal(str(self.tax_amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        if self.tax_amount is not None else None
                    )
                    cur_total = (
                        Decimal(str(self.total_amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        if self.total_amount is not None else None
                    )
                    if (
                        cur_subtotal != orig_subtotal
                        or cur_tax != orig_tax_amount
                        or cur_total != orig_total_amount
                    ):
                        raise ValidationError(
                            "Cannot modify financial amounts on a non-DRAFT invoice. Issue a Credit Note instead."
                        )

    def clean(self):  
        super().clean()     
        if self.subtotal is not None:
            self.subtotal = Decimal(str(self.subtotal)).quantize(
                Decimal('0.01'), 
                rounding=ROUND_HALF_UP
            )
        if self.tax_amount is not None:
            self.tax_amount = Decimal(str(self.tax_amount)).quantize(
                Decimal('0.01'), 
                rounding=ROUND_HALF_UP
            )
        if self.total_amount is not None:
            self.total_amount = Decimal(str(self.total_amount)).quantize(
                Decimal('0.01'), 
                rounding=ROUND_HALF_UP
            )
        if self.dispatch and self.dispatch.dispatch_date and self.invoice_date and self.invoice_date < self.dispatch.dispatch_date:
            raise ValidationError({'invoice_date': 'Invoice date cannot be earlier than the physical dispatch date.'})
        self._validate_state_and_immutability()

    def save(self, *args, **kwargs):
        # Auto-calculate total amount based on dispatch volume and selling price only on DRAFT creation (no factory cost fallback)
        if self.dispatch and self.dispatch.product and not self.pk and self.status == 'DRAFT':
            if (
                self.dispatch.sales_order_item_id
                and self.dispatch.sales_order_item
                and self.dispatch.sales_order_item.unit_price
            ):
                price = self.dispatch.sales_order_item.unit_price
            else:
                price = self.dispatch.product.selling_price or Decimal('0.00')
            self.subtotal = (self.dispatch.quantity_dispatched or Decimal('0.00')) * price
            self.total_amount = self.subtotal

        if self.subtotal is not None:
            self.subtotal = Decimal(str(self.subtotal)).quantize(
                Decimal('0.01'), 
                rounding=ROUND_HALF_UP
            )
        if self.tax_amount is not None:
            self.tax_amount = Decimal(str(self.tax_amount)).quantize(
                Decimal('0.01'), 
                rounding=ROUND_HALF_UP
            )
        if self.total_amount is not None:
            self.total_amount = Decimal(str(self.total_amount)).quantize(
                Decimal('0.01'), 
                rounding=ROUND_HALF_UP
            )
       
        if not self.invoice_number:
            self.invoice_number = DocumentSequence.get_next_number('SALES_INVOICE', 'SINV')

        self.full_clean()
        with transaction.atomic():
            super().save(*args, **kwargs)
            self._sync_orig_state()
            if self.pk:
                self._sync_finance_entry()

    def transition(self, new_status, save=True):
        """Explicitly transition invoice status through the allowed state machine."""
        if save and self.pk:
            with transaction.atomic():
                db_status = (
                    SalesInvoice.objects.select_for_update()
                    .filter(pk=self.pk)
                    .values_list('status', flat=True)
                    .first()
                )
                current = db_status if db_status is not None else (self._orig_status or self.status)
                if new_status == current:
                    self.status = current
                    self._sync_orig_state()
                    return self.status
                allowed = self.ALLOWED_TRANSITIONS.get(current, set())
                if new_status not in allowed:
                    raise ValidationError({
                        'status': f"Invalid invoice status transition from '{current}' to '{new_status}'."
                    })
                if new_status == 'CANCELLED' and self.total_paid > Decimal('0.00'):
                    raise ValidationError({
                        'status': "Cannot cancel an invoice that has recorded payments. Issue a Credit Note instead."
                    })
                self.status = new_status
                SalesInvoice.objects.filter(pk=self.pk).update(status=new_status)
                self._sync_orig_state()
                self._sync_finance_entry()
            return self.status

        current = self._orig_status or self.status
        if new_status == current:
            return self.status
        allowed = self.ALLOWED_TRANSITIONS.get(current, set())
        if new_status not in allowed:
            raise ValidationError({
                'status': f"Invalid invoice status transition from '{current}' to '{new_status}'."
            })
        if new_status == 'CANCELLED' and self.total_paid > Decimal('0.00'):
            raise ValidationError({
                'status': "Cannot cancel an invoice that has recorded payments. Issue a Credit Note instead."
            })
        self.status = new_status
        return self.status

    def _sync_finance_entry(self):
        """Auto-posts/updates revenue entry in General Ledger (FinanceEntry) for posted invoices,
        and removes orphaned REVENUE/SALES entries when an unpaid invoice is cancelled."""
        if self.status == 'CANCELLED':
            FinanceEntry.objects.filter(
                sales_invoice=self,
                entry_type='REVENUE',
                category='SALES',
            ).delete()
            return
        if self.status in ['POSTED', 'PAID', 'PARTIALLY_PAID'] and self.total_amount and self.total_amount > Decimal('0.00'):
            entry_date = self.invoice_date or timezone.now().date()
            FinanceEntry.objects.update_or_create(
                sales_invoice=self,
                category='SALES',
                entry_type='REVENUE',
                defaults={
                    'amount': self.total_amount,
                    'entry_date': entry_date
                }
            )

    @property
    def payments(self):
        return self.sales_payments

    @property
    def total_paid(self):
        """Calculates exact total payments collected for this sales invoice."""
        total = self.sales_payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        return Decimal(str(total)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    @property
    def remaining_balance(self):
        """Calculates accurate live remaining balance on the sales invoice."""
        total = self.total_amount or Decimal('0.00')
        rem = total - self.total_paid
        return max(Decimal('0.00'), rem.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

    def update_payment_status(self, save=True):
        """Auto-updates customer invoice status based on incoming payments."""
        paid = self.total_paid
        total = self.total_amount or Decimal('0.00')
        
        if paid >= total and total > Decimal('0.00'):
            new_status = 'PAID'
        elif paid > Decimal('0.00'):
            new_status = 'PARTIALLY_PAID'
        else:
            new_status = self.status

        if self.status != new_status:
            self.transition(new_status, save=save)
        return self.status

    def recalculate_totals(self, save=True):
        """Recalculates subtotal, tax_amount, and total_amount based on child SalesInvoiceLine items."""
        current_status = self.status
        if self.pk:
            db_status = (
                SalesInvoice.objects.filter(pk=self.pk)
                .values_list('status', flat=True)
                .first()
            )
            if db_status is not None:
                current_status = db_status
        if current_status != 'DRAFT':
            raise ValidationError(
                "Cannot recalculate totals on a non-DRAFT invoice. Issue a Credit Note instead."
            )
        lines = list(self.lines.all())
        if lines:
            self.subtotal = sum(Decimal(str(l.subtotal or '0.00')) for l in lines).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            self.tax_amount = sum(Decimal(str(l.tax_amount or '0.00')) for l in lines).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            self.total_amount = sum(Decimal(str(l.total_price or '0.00')) for l in lines).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if save and self.pk:
            SalesInvoice.objects.filter(pk=self.pk).update(
                subtotal=self.subtotal,
                tax_amount=self.tax_amount,
                total_amount=self.total_amount
            )
            self._sync_orig_state()
            self._sync_finance_entry()

    def __str__(self):
        return f"Sales Invoice #{self.invoice_number} — ${self.total_amount:.2f} ({self.customer.customer_name if self.customer else 'N/A'}) [{self.get_status_display()}]"

class SalesInvoiceLine(models.Model):
    invoice = models.ForeignKey(SalesInvoice, on_delete=models.CASCADE, related_name='lines')
    sales_order_item = models.ForeignKey(SalesOrderItem, on_delete=models.SET_NULL, null=True, blank=True, related_name='invoice_lines')
    product = models.ForeignKey('Product', on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=14, decimal_places=4, validators=[MinValueValidator(Decimal('0.01'))])
    unit_price = models.DecimalField(max_digits=16, decimal_places=2, validators=[MinValueValidator(Decimal('0.00'))])
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'), help_text="Tax percentage (e.g. 16.00 for 16% VAT).")
    tax_amount = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'))
    subtotal = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'))
    total_price = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'))

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity__gt=Decimal('0.0000')),
                name='salesinvline_qty_positive',
            ),
        ]

    def _assert_invoice_draft(self):
        if self.invoice_id:
            inv_status = (
                SalesInvoice.objects.filter(pk=self.invoice_id)
                .values_list('status', flat=True)
                .first()
            )
            if inv_status is None and self.invoice:
                inv_status = self.invoice.status
            if inv_status and inv_status != 'DRAFT':
                raise ValidationError(
                    "Cannot modify lines on a non-DRAFT invoice. Issue a Credit Note instead."
                )

    def clean(self):
        super().clean()
        self._assert_invoice_draft()

    def save(self, *args, **kwargs):
        self._assert_invoice_draft()
        qty = Decimal(str(self.quantity or '0.00'))
        price = Decimal(str(self.unit_price or '0.00'))
        rate = Decimal(str(self.tax_rate or '0.00'))

        self.subtotal = (qty * price).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        self.tax_amount = (self.subtotal * (rate / Decimal('100.00'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        self.total_price = (self.subtotal + self.tax_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        self.full_clean()
        super().save(*args, **kwargs)
        if self.invoice_id:
            self.invoice.recalculate_totals(save=True)

    def delete(self, *args, **kwargs):
        self._assert_invoice_draft()
        inv = self.invoice
        result = super().delete(*args, **kwargs)
        if inv and inv.pk:
            inv.recalculate_totals(save=True)
        return result

    def __str__(self):
        return f"Invoice Line: {self.product.name} ({self.quantity} @ ${self.unit_price})"

class CreditNote(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        POSTED = 'POSTED', 'Posted'
        REFUNDED = 'REFUNDED', 'Refunded'

    STATUS_CHOICES = Status.choices
    credit_note_id = models.AutoField(primary_key=True)
    credit_note_number = models.CharField(max_length=64, unique=True, editable=False, blank=True)
    invoice = models.ForeignKey('SalesInvoice', on_delete=models.SET_NULL, null=True, blank=True, related_name='credit_notes')
    customer = models.ForeignKey('Customer', on_delete=models.PROTECT, related_name='credit_notes', null=True, blank=True)
    issue_date = models.DateField(default=timezone.now, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT, db_index=True)
    subtotal = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'))
    tax_amount = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'))
    total_amount = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'))
    applied_amount = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'))
    reason = models.CharField(max_length=255, blank=True, default='')

    @property
    def remaining_credit(self):
        """Calculates available remaining credit balance on this credit note."""
        total = self.total_amount or Decimal('0.00')
        applied = self.applied_amount or Decimal('0.00')
        return max(Decimal('0.00'), (total - applied).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

    def save(self, *args, **kwargs):
        if not self.credit_note_number:
            self.credit_note_number = DocumentSequence.get_next_number('CREDIT_NOTE', 'CN')
        if not self.customer and self.invoice and self.invoice.customer:
            self.customer = self.invoice.customer
        if self.applied_amount is None:
            self.applied_amount = Decimal('0.00')
        self.full_clean()
        with transaction.atomic():
            super().save(*args, **kwargs)
            if self.pk:
                self._sync_finance_entry()

    def _sync_finance_entry(self):
        """Auto-posts/updates ledger entry in General Ledger (FinanceEntry) for posted credit notes."""
        if self.status in ['POSTED', 'REFUNDED'] and self.total_amount and self.total_amount > Decimal('0.00'):
            entry_date = self.issue_date or timezone.now().date()
            if self.invoice_id:
                entry_type = 'EXPENSE'
                category = 'CUSTOMER_REFUND'
            else:
                entry_type = 'RECEIPT'
                category = 'CUSTOMER_CREDIT_LIABILITY'
            FinanceEntry.objects.update_or_create(
                credit_note=self,
                defaults={
                    'sales_invoice': self.invoice,
                    'entry_type': entry_type,
                    'category': category,
                    'amount': self.total_amount,
                    'entry_date': entry_date,
                    'reference_document': self.credit_note_number,
                },
            )

    def recalculate_totals(self, save=True):
        lines = list(self.lines.all())
        if lines:
            self.subtotal = sum(Decimal(str(l.subtotal or '0.00')) for l in lines).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            self.tax_amount = sum(Decimal(str(l.tax_amount or '0.00')) for l in lines).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            self.total_amount = sum(Decimal(str(l.total_price or '0.00')) for l in lines).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            self.subtotal = Decimal('0.00')
            self.tax_amount = Decimal('0.00')
            self.total_amount = Decimal('0.00')
        if save and self.pk:
            CreditNote.objects.filter(pk=self.pk).update(
                subtotal=self.subtotal,
                tax_amount=self.tax_amount,
                total_amount=self.total_amount
            )
            self._sync_finance_entry()

    def __str__(self):
        return f"Credit Note #{self.credit_note_number} — ${self.total_amount:.2f} (Avail: ${self.remaining_credit:.2f}) [{self.get_status_display()}]"

class CreditNoteLine(models.Model):
    credit_note = models.ForeignKey(CreditNote, on_delete=models.CASCADE, related_name='lines')
    product = models.ForeignKey('Product', on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=14, decimal_places=4, validators=[MinValueValidator(Decimal('0.01'))])
    unit_price = models.DecimalField(max_digits=16, decimal_places=2, validators=[MinValueValidator(Decimal('0.00'))])
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0.00'), help_text="Tax percentage.")
    tax_amount = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'))
    subtotal = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'))
    total_price = models.DecimalField(max_digits=16, decimal_places=2, default=Decimal('0.00'))

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity__gt=Decimal('0.0000')),
                name='cnline_qty_positive',
            ),
        ]

    def save(self, *args, **kwargs):
        qty = Decimal(str(self.quantity or '0.00'))
        price = Decimal(str(self.unit_price or '0.00'))
        rate = Decimal(str(self.tax_rate or '0.00'))

        self.subtotal = (qty * price).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        self.tax_amount = (self.subtotal * (rate / Decimal('100.00'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        self.total_price = (self.subtotal + self.tax_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        self.full_clean()
        super().save(*args, **kwargs)
        if self.credit_note_id:
            self.credit_note.recalculate_totals(save=True)

    def __str__(self):
        return f"CN Line: {self.product.name} ({self.quantity} @ ${self.unit_price})"

class SalesInvoicePayments(models.Model):
    invoice = models.ForeignKey('SalesInvoice', on_delete=models.CASCADE, related_name='sales_payments')
    amount = models.DecimalField(max_digits=16, decimal_places=2, validators=[MinValueValidator(Decimal('0.01'))])
    payment_method = models.CharField(max_length=50, choices=[('CASH', 'Cash'), ('CARD', 'Card Transfer'), ('TRANSFER', 'Bank Transfer')])
    reference_number = models.CharField(max_length=100, blank=True)
    paid_at = models.DateTimeField(auto_now_add=True)

    def _assert_invoice_payable(self):
        if self.invoice_id:
            inv_status = (
                SalesInvoice.objects.filter(pk=self.invoice_id)
                .values_list('status', flat=True)
                .first()
            )
            if inv_status is None and self.invoice:
                inv_status = self.invoice.status
            if inv_status in ('DRAFT', 'CANCELLED'):
                raise ValidationError({
                    'invoice': "Cannot record payment against a DRAFT or CANCELLED invoice. Post the invoice first."
                })

    def clean(self):
        super().clean()
        self._assert_invoice_payable()
        method = (self.payment_method or '').upper()
        ref_num = (self.reference_number or '').strip()
        requires_reference = ['CARD', 'BANK']

        if method in requires_reference and not ref_num:
            raise ValidationError({
                'reference_number': "A reference number (transaction ID or deposit confirmation) is required for payments made by card or bank transfer."
            })

    def save(self, *args, **kwargs):
        self._assert_invoice_payable()
        self.full_clean()
        with transaction.atomic():
            super().save(*args, **kwargs)
            if self.invoice_id:
                self.invoice.refresh_from_db()
                self.invoice.update_payment_status(save=True)
                payment_date = self.paid_at.date() if (self.paid_at and hasattr(self.paid_at, 'date')) else timezone.now().date()
                FinanceEntry.objects.update_or_create(
                    payment=self,
                    defaults={
                        'sales_invoice': self.invoice,
                        'entry_type': 'RECEIPT',
                        'category': 'ACCOUNTS_RECEIVABLE',
                        'amount': self.amount,
                        'entry_date': payment_date,
                        'reference_document': self.reference_number or self.invoice.invoice_number,
                    },
                )

    def delete(self, *args, **kwargs):
        inv = self.invoice
        super().delete(*args, **kwargs)
        if inv and inv.pk:
            inv.update_payment_status(save=True)
class PurchaseInvoice(models.Model):
    class Status(models.TextChoices):
        PAID = 'PAID', 'Paid'
        UNPAID = 'UNPAID', 'Unpaid'
        PARTIAL = 'PARTIAL', 'Partially Paid'

    STATUS_CHOICES = Status.choices
    invoice_id = models.AutoField(primary_key=True)
    invoice_number = models.CharField(max_length=50, unique=True, null=True, blank=True, help_text="Unique identifier for the purchase invoice from the supplier.")
    supplier = models.ForeignKey('Supplier', on_delete=models.PROTECT, related_name='purchase_invoices')
    procurement_order = models.ForeignKey('ProcurementOrder', on_delete=models.PROTECT, blank=True, null=True, related_name='purchase_invoices')
    invoice_date = models.DateField(default=timezone.now, db_index=True)
    total_amount = models.DecimalField(max_digits=16, decimal_places=2, editable=False, default=Decimal('0.00'))

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.UNPAID, db_index=True)
    paid_date = models.DateField(null=True, blank=True, editable=False, help_text="Date when this invoice was fully settled.")
    created_at = models.DateTimeField(auto_now_add=True)

    def clean(self):
        super().clean()
        
        if self.procurement_order:
            po_date = getattr(self.procurement_order, 'order_date', None)
            
            if po_date and self.invoice_date and self.invoice_date < po_date:
                raise ValidationError({'invoice_date': 'Invoice date cannot be earlier than the procurement order date.'})
            
            if self.procurement_order.supplier != self.supplier:
                raise ValidationError({'supplier': 'The supplier on the invoice must match the supplier on the procurement order.'})
            
    def save(self, *args, **kwargs):
        if self.procurement_order:
            self.total_amount = self.procurement_order.total_cost
        else:
            if not self.total_amount:
                self.total_amount = Decimal('0.00')

        self.total_amount = Decimal(str(self.total_amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        if not self.invoice_date:
            self.invoice_date = timezone.now().date()
        
        self.full_clean()    
        super().save(*args, **kwargs)
    
    @property
    def total_paid(self):
        """Calculates total payments made for this purchase invoice."""
        if not self.pk:
            return Decimal('0.00')
        total = self.payments.aggregate(total=models.Sum('amount'))['total'] or Decimal('0.00')
        return Decimal(str(total)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    @property
    def remaining_balance(self):
        """Calculates live outstanding balance owed to the supplier."""
        invoice_total = self.total_amount or Decimal('0.00')
        balance = invoice_total - self.total_paid
        return max(Decimal('0.00'), balance.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

    def update_payment_status(self, save=True):
        """Auto-updates supplier bill status and paid_date stamp based on outgoing payments."""
        total_paid = self.total_paid
        invoice_total = self.total_amount or Decimal('0.00')
        
        if total_paid >= invoice_total and invoice_total > Decimal('0.00'):
            self.status = 'PAID'
            if not self.paid_date:
                latest = self.payments.order_by('-paid_at').first()
                if latest and latest.paid_at:
                    self.paid_date = latest.paid_at.date()
                else:
                    self.paid_date = timezone.now().date()
        elif total_paid > Decimal('0.00'):
            self.status = 'PARTIAL'
            self.paid_date = None
        else:
            self.status = 'UNPAID'
            self.paid_date = None

        if save and self.pk:
            PurchaseInvoice.objects.filter(pk=self.pk).update(
                status=self.status,
                paid_date=self.paid_date
            )
        return self.status


    def __str__(self):
        # Prevents AttributeError if supplier or total_amount is empty on a new form
        supplier_name = self.supplier.name if self.supplier else "No Supplier Selected"
        invoice_total = self.total_amount or Decimal('0.00')
        inv_number = self.invoice_number or "New"
        return f"Purchase Invoice #{inv_number} — ${invoice_total} ({supplier_name})"
class PurchasePayment(models.Model):
    PAYMENT_METHOD_CHOICES = [
        ('CASH', 'Cash'),
        ('TRANSFER', 'Bank Transfer'),
        ('CHEQUE', 'Cheque'),
    ]

    payment_id = models.AutoField(primary_key=True)
    purchase_invoice = models.ForeignKey(PurchaseInvoice, on_delete=models.CASCADE, related_name='payments')
    amount = models.DecimalField(max_digits=16, decimal_places=2, validators=[MinValueValidator(Decimal('0.01'))])
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHOD_CHOICES, default='TRANSFER')
    paid_at = models.DateTimeField(default=timezone.now)
    reference_number = models.CharField(max_length=100, blank=True, null=True, default='')

    def clean(self):
        super().clean()
        if self.purchase_invoice_id and self.amount:
            already_paid = self.purchase_invoice.payments.exclude(pk=self.pk).aggregate(
                total=models.Sum('amount')
            )['total'] or Decimal('0.00')
            remaining = (self.purchase_invoice.total_amount or Decimal('0.00')) - already_paid
            if self.amount > remaining:
                raise ValidationError({
                    'amount': f"Payment of ${self.amount} exceeds remaining bill balance of ${remaining:.2f}."
                })

        if self.payment_method in ['TRANSFER', 'CHEQUE'] and not self.reference_number:
            raise ValidationError({
                'reference_number': "A reference number (transaction ID or deposit confirmation) is required for payments made by card or bank transfer."
            })

    def save(self, *args, **kwargs):
        # Keeps native Django field validations active
        self.full_clean()
        with transaction.atomic():
            super().save(*args, **kwargs)
            self.purchase_invoice.update_payment_status()

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            invoice = self.purchase_invoice
            super().delete(*args, **kwargs)
            invoice.update_payment_status()

class Return(models.Model):
    class QualityControlStatus(models.TextChoices):
        PENDING = 'PENDING', 'Pending Inspection'
        APPROVED = 'APPROVED', 'Approved'
        REJECTED = 'REJECTED', 'Rejected'

    STATUS_TYPE_CHOICES = QualityControlStatus.choices
    return_id = models.AutoField(primary_key=True)
    dispatch = models.ForeignKey('DispatchRecord', on_delete=models.CASCADE)
    customer = models.ForeignKey('Customer', on_delete=models.CASCADE) 
    quantity_returned = models.DecimalField(max_digits=14, decimal_places=4, validators=[MinValueValidator(Decimal('0.0000'))], help_text="Quantity returned must be a positive amount greater than zero.")
    reason_for_return = models.TextField(max_length=255, default='No reason provided')
    
    quality_control_status = models.CharField(max_length=255, choices=QualityControlStatus.choices, default=QualityControlStatus.PENDING)
    return_warehouse_location = models.CharField(max_length=255, default='Main Warehouse')

    def clean(self):
        super().clean()
        if self.dispatch_id and self.quantity_returned is not None:
            already_returned = (
                Return.objects.filter(dispatch_id=self.dispatch_id)
                .exclude(pk=self.pk)
                .aggregate(total=Sum('quantity_returned'))['total']
                or Decimal('0.00')
            )
            if already_returned + self.quantity_returned > self.dispatch.quantity_dispatched:
                raise ValidationError({
                    'quantity_returned': 'Returns exceed the quantity dispatched.'
                })

    def save(self, *args, **kwargs):
        # 1. Detect historical state to prevent duplicate stock updates on multiple edits
        previously_approved = False
        if self.pk:
            previously_approved = Return.objects.filter(pk=self.pk, quality_control_status='APPROVED').exists()

        # 2. Execute ceiling check, dispatch row lock, and database operations in one atomic pass (FIN-08)
        with transaction.atomic():
            locked_dispatch = None
            if self.dispatch_id:
                locked_dispatch = DispatchRecord.objects.select_for_update().get(pk=self.dispatch_id)
                self.dispatch = locked_dispatch
            self.full_clean()
            super().save(*args, **kwargs)

            # If return is approved, adjust inventory and issue CreditNote
            if self.quality_control_status == 'APPROVED' and not previously_approved:
                product = locked_dispatch.product if locked_dispatch else None

                # Locate the originating billed SalesInvoice
                invoice_record = None
                if locked_dispatch:
                    invoice_record = SalesInvoice.objects.filter(dispatch=locked_dispatch).first()
                    if not invoice_record and locked_dispatch.sales_order_item and locked_dispatch.sales_order_item.sales_order:
                        invoice_record = locked_dispatch.sales_order_item.sales_order.invoices.first()

                # Determine unit price billed (customer selling price snapshot, not factory cost)
                unit_price_billed = Decimal('0.00')
                if locked_dispatch and locked_dispatch.sales_order_item and locked_dispatch.sales_order_item.unit_price:
                    unit_price_billed = locked_dispatch.sales_order_item.unit_price
                elif product and product.selling_price:
                    unit_price_billed = product.selling_price

                # Step A: Issue CreditNote and CreditNoteLine
                if product:
                    cust = self.customer or (invoice_record.customer if invoice_record else None)
                    if cust:
                        credit_note = CreditNote.objects.create(
                            invoice=invoice_record,
                            customer=cust,
                            issue_date=timezone.now().date(),
                            status='POSTED',
                            reason=self.reason_for_return or f'Customer RMA Return (Dispatch #{locked_dispatch.dispatch_code if locked_dispatch else self.dispatch_id})'
                        )
                        CreditNoteLine.objects.create(
                            credit_note=credit_note,
                            product=product,
                            quantity=self.quantity_returned,
                            unit_price=unit_price_billed,
                            tax_rate=Decimal('0.00'),
                            tax_amount=Decimal('0.00'),
                            subtotal=self.quantity_returned * unit_price_billed,
                            total_price=self.quantity_returned * unit_price_billed
                        )
                        credit_note.recalculate_totals(save=True)
                        credit_note._sync_finance_entry()

                        # Auto-apply credit note against open customer invoices if any exist
                        from .services import apply_credit_note_to_open_invoices
                        apply_credit_note_to_open_invoices(credit_note)

                # Step B: Return physical items back into warehouse inventory and log transaction
                if product and self.quantity_returned > Decimal('0.00'):
                    from core.services import stock
                    stock.return_to_stock(
                        product,
                        self.return_warehouse_location or 'Main Warehouse',
                        self.quantity_returned,
                        reference=f"RET-{self.return_id}",
                        movement='ADJUSTMENT',
                        dispatch_record=locked_dispatch,
                        notes=f"RMA Return #{self.return_id} Restock: {self.reason_for_return}",
                    )

    def __str__(self):
        return f"Return #{self.return_id} — {self.quantity_returned} units from Dispatch #{self.dispatch.dispatch_id} ({self.quality_control_status})"        

class FinanceEntry(models.Model):
    finance_entry_id = models.AutoField(primary_key=True)
    ENTRY_TYPE_CHOICES = [
        ('REVENUE', 'Revenue'),
        ('EXPENSE', 'Expense'),
        ('RECEIPT', 'Receipt'),
    ]
    ENTRY_CATEGORY_CHOICES = [
        ('SALES', 'Sales'),
        ('LABOR', 'Labor cost'),
        ('OVERHEAD', 'Overhead'),
        ('PROCUREMENT', 'material Procurement'),
        ('CUSTOMER_REFUND', 'Customer refund'),
        ('LOSS', 'Inventory Loss'),
        ('ACCOUNTS_RECEIVABLE', 'Accounts Receivable'),
        ('CUSTOMER_CREDIT_LIABILITY', 'Customer Credit Liability'),
    ]
    entry_code = models.CharField(
        max_length=64,
        unique=True,
        editable=False,
        db_index=True,
        null=True,
        blank=True,
        help_text="Unique sequential financial voucher number (e.g. FE-YYYYMM-XXXX)."
    )
    entry_type = models.CharField(max_length=16, choices=ENTRY_TYPE_CHOICES, default='EXPENSE', db_index=True)
    category = models.CharField(max_length=32, choices=ENTRY_CATEGORY_CHOICES, default='SALES', db_index=True)
    procurement_order = models.ForeignKey('ProcurementOrder', on_delete=models.PROTECT, null=True, blank=True, related_name='financial_entries')
    sales_invoice = models.ForeignKey('SalesInvoice', on_delete=models.PROTECT, null=True, blank=True, related_name='financial_entries')
    credit_note = models.ForeignKey('CreditNote', on_delete=models.PROTECT, null=True, blank=True, related_name='financial_entries')
    payment = models.ForeignKey('SalesInvoicePayments', on_delete=models.PROTECT, null=True, blank=True, related_name='financial_entries')
    material_variance = models.ForeignKey('MaterialVarianceRecord', on_delete=models.PROTECT, null=True, blank=True, related_name='financial_entries')
    amount = models.DecimalField(max_digits=16, decimal_places=2, validators=[MinValueValidator(Decimal('0.00'))], help_text="Amount must be a positive amount greater than zero.")
    entry_date = models.DateField(db_index=True)
    timestamp = models.DateTimeField(default=timezone.now, db_index=True, help_text="Timestamp of ledger entry.")
    reference_document = models.CharField(max_length=128, blank=True, null=True, help_text="Reference document code (e.g. SINV-..., PO-...).")
    description = models.TextField(blank=True, null=True, help_text="Audit notes or transaction description.")
    logged_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='finance_entries')

    def clean(self):
        if self.entry_type == 'REVENUE' and self.category in {
            'PROCUREMENT', 'LOSS', 'LABOR', 'OVERHEAD',
            'ACCOUNTS_RECEIVABLE', 'CUSTOMER_CREDIT_LIABILITY', 'CUSTOMER_REFUND',
        }:
            raise ValidationError(f"A Revenue entry cannot be categorized under {self.get_category_display()}.")
        if self.entry_type == 'RECEIPT' and self.category not in {
            'ACCOUNTS_RECEIVABLE', 'CUSTOMER_CREDIT_LIABILITY',
        }:
            raise ValidationError(f"A Receipt entry cannot be categorized under {self.get_category_display()}.")
        if self.entry_type == 'EXPENSE' and self.category in {
            'SALES', 'ACCOUNTS_RECEIVABLE', 'CUSTOMER_CREDIT_LIABILITY',
        }:
            raise ValidationError(f"An Expense entry cannot be categorized under {self.get_category_display()}.")
        if self.material_variance and (self.entry_type != 'EXPENSE' and self.category != 'LOSS'):
            raise ValidationError("Entries tied to a Material Variance Record must be set as an Expense under the Loss category.")

    def save(self, *args, **kwargs):
        # Sync timestamp & entry_date
        if not self.entry_date:
            self.entry_date = self.timestamp.date() if self.timestamp else timezone.now().date()
        elif not self.timestamp:
            self.timestamp = timezone.now()

        # Auto-resolve reference_document if missing
        if not self.reference_document:
            if self.credit_note and self.credit_note.credit_note_number:
                self.reference_document = self.credit_note.credit_note_number
            elif self.payment and self.payment.reference_number:
                self.reference_document = self.payment.reference_number
            elif self.sales_invoice and self.sales_invoice.invoice_number:
                self.reference_document = self.sales_invoice.invoice_number
            elif self.procurement_order:
                self.reference_document = f"PO #{self.procurement_order.procurement_order_id}"
            elif self.material_variance:
                self.reference_document = f"Variance #{self.material_variance.pk}"

        # Auto-generate entry_code atomically via DocumentSequence
        if not self.entry_code:
            self.entry_code = DocumentSequence.get_next_number('FINANCE_ENTRY', 'FE', target_date=self.timestamp or self.entry_date)

        self.full_clean()
        super().save(*args, **kwargs)

    class Meta:
        permissions = [
            ('view_financial_reports', 'Can view financial reports'),
        ]

    def __str__(self):
        return f"{self.entry_code or f'FE-#{self.finance_entry_id}'} - {self.get_entry_type_display()} (KES {self.amount:,.2f})"


class ProcessExecutionLog(models.Model):
    PROCESS_TYPE_CHOICES = [
        ('STOCK_ALLOCATION', 'Stock Allocation & Component Reservation'),
        ('MRP_EVALUATION', 'MRP Shortage Evaluation'),
        ('PO_DRAFT', 'Auto-Draft Purchase Order'),
        ('BATCH_DOWNSCALE', 'Batch Downscale Target'),
        ('AUTO_RESUME', 'Auto-Resume On-Hold Order'),
        ('RECONCILIATION', 'Stock & Consumption Reconciliation'),
        ('ORDER_SYNC', 'Database & Order Synchronization'),
        ('AVCO_RECALCULATION', 'AVCO Recalculation'),
        ('STOCK_ADJUSTMENT', 'Manual Stock Adjustment Approval'),
        ('OVER_DELIVERY_APPROVAL', 'Over-Delivery Exception Approval'),
    ]

    LEVEL_CHOICES = [
        ('DEBUG', 'Debug'),
        ('INFO', 'Information'),
        ('SUCCESS', 'Success'),
        ('WARNING', 'Warning'),
        ('ERROR', 'Error'),
    ]

    log_id = models.AutoField(primary_key=True)
    log_code = models.CharField(
        max_length=32,
        unique=True,
        editable=False,
        db_index=True,
        blank=True,
        null=True,
        help_text="Unique business identifier (e.g. PEL-00001)."
    )
    event_title = models.CharField(
        max_length=128,
        blank=True,
        default='',
        help_text="Concise operational title for stepper and timeline display."
    )
    process_type = models.CharField(max_length=40, choices=PROCESS_TYPE_CHOICES, db_index=True)
    level = models.CharField(max_length=10, choices=LEVEL_CHOICES, default='INFO', db_index=True)
    message = models.TextField(help_text="Human-readable operational execution summary.")
    details = models.JSONField(default=dict, blank=True, help_text="Structured operational metadata, component IDs, and delta metrics.")
    logged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='execution_logs',
        help_text="User/Supervisor attributing this operational execution event."
    )
    production_order = models.ForeignKey(
        'ProductionOrder',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='execution_logs',
        help_text="Associated Production Order."
    )
    work_order = models.ForeignKey(
        'WorkOrder',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='execution_logs',
        help_text="Associated Work Order blueprint."
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = "Process Execution Log"
        verbose_name_plural = "Process Execution Logs"

    def save(self, *args, **kwargs):
        if not self.log_code:
            if self.log_id:
                self.log_code = f"PEL-{self.log_id:05d}"
            else:
                try:
                    last_obj = ProcessExecutionLog.objects.order_by('-log_id').values('log_id').first()
                    next_id = (last_obj['log_id'] + 1) if last_obj else 1
                    self.log_code = f"PEL-{next_id:05d}"
                except Exception:
                    pass

        try:
            super().save(*args, **kwargs)
        except Exception:
            # Fallback if next_id collided concurrently: insert with null, then update
            self.log_code = None
            super().save(*args, **kwargs)

        if self.log_id and self.log_code != f"PEL-{self.log_id:05d}":
            self.log_code = f"PEL-{self.log_id:05d}"
            super().save(update_fields=['log_code'])

    def __str__(self):
        code_ref = ""
        if self.production_order:
            code_ref = f" [PO: {self.production_order.production_order_code or self.production_order_id}]"
        elif self.work_order:
            code_ref = f" [WO: {self.work_order.work_order_code or self.work_order_id}]"
        identifier = self.log_code or f"PEL-#{self.log_id}"
        return f"{identifier} [{self.level}] {self.get_process_type_display()}{code_ref} - {self.message[:60]}"


