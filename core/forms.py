from decimal import Decimal
from django import forms
from django.core.exceptions import ValidationError
from django.forms import inlineformset_factory
from .models import (
    assert_no_cycle,
    BillOfMaterial,
    BOMItem,
    CreditNote,
    Customer,
    DispatchRecord,
    ProcurementOrder,
    Product,
    PurchaseOrder,
    Return,
    SalesInvoice,
    SalesInvoicePayments,
    SalesOrder,
    SalesOrderItem,
    StockAdjustment,
    WorkOrder,
)

class WorkOrderForm(forms.ModelForm):
    """
    Custom ModelForm for WorkOrder instances in Django Admin.
    Dynamically adjusts field requirements, labels, and help texts based on
    whether the WorkOrder is classified as PRODUCTION or PACKAGING.
    """
    class Meta:
        model = WorkOrder
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Resolve current category classification
        category = None
        if self.instance and self.instance.pk and self.instance.category:
            category = self.instance.category
        elif self.initial and self.initial.get('category'):
            category = self.initial.get('category')
        elif self.instance and getattr(self.instance, 'product', None):
            if self.instance.product.product_type == 'FINISHED':
                category = 'PACKAGING'
            elif self.instance.product.product_type == 'INTERMEDIATE':
                category = 'PRODUCTION'

        if category == 'PACKAGING':
            if 'parent_work_order' in self.fields:
                self.fields['parent_work_order'].required = False
                self.fields['parent_work_order'].label = "Source Bulk Batch (Parent WO)"
            if 'quantity_produced' in self.fields:
                self.fields['quantity_produced'].label = "Target Pack Count (Units/Tins)"
                self.fields['quantity_produced'].help_text = "Total discrete containers to fill."
            if 'actual_quantity_produced' in self.fields:
                self.fields['actual_quantity_produced'].label = "Actual Quantity Produced (Units/Tins)"
                self.fields['actual_quantity_produced'].help_text = "Actual count of filled containers produced by operator to save to inventory."
        else:
            if 'parent_work_order' in self.fields:
                self.fields['parent_work_order'].required = False
            if 'quantity_produced' in self.fields:
                self.fields['quantity_produced'].label = "Bulk Yield Target (kg/L)"
                self.fields['quantity_produced'].help_text = "Total bulk weight/volume to mix."
            if 'actual_quantity_produced' in self.fields:
                self.fields['actual_quantity_produced'].label = "Actual Quantity Produced (kg/L)"
                self.fields['actual_quantity_produced'].help_text = "Actual bulk weight/volume produced by operator to save to inventory."

    def clean(self):
        cleaned_data = super().clean()
        qty = cleaned_data.get('quantity_produced')
        actual_qty = cleaned_data.get('actual_quantity_produced')
        category = cleaned_data.get('category') or getattr(self.instance, 'category', None)
        product = cleaned_data.get('product') or getattr(self.instance, 'product', None)

        if product:
            if product.product_type == 'INTERMEDIATE':
                category = 'PRODUCTION'
            elif product.product_type == 'FINISHED':
                category = 'PACKAGING'
            cleaned_data['category'] = category
            self.instance.category = category

        if qty is None or qty <= 0:
            field_name = 'quantity_produced'
            label = "Bulk Yield Target (kg/L)" if category == 'PRODUCTION' else "Target Pack Count (Units/Tins)"
            self.add_error(field_name, f"{label} must be a positive number greater than 0.00.")

        if actual_qty is not None and actual_qty < 0:
            self.add_error('actual_quantity_produced', "Actual Quantity Produced cannot be negative.")

        return cleaned_data

    def add_error(self, field, error):
        """
        Safely captures validation errors raised against model fields that are
        not present on the form (e.g. status, target_quantity) and attaches them as non-field errors
        (or maps target_quantity to quantity_produced) to prevent ValueError crashes in Django admin.
        """
        if isinstance(error, ValidationError) and hasattr(error, 'error_dict'):
            for f, error_list in list(error.error_dict.items()):
                if f in self.fields:
                    target_field = f
                elif f == 'target_quantity' and 'quantity_produced' in self.fields:
                    target_field = 'quantity_produced'
                else:
                    target_field = None
                self.add_error(target_field, error_list)
            return

        if field is not None and field not in self.fields:
            if field == 'target_quantity' and 'quantity_produced' in self.fields:
                field = 'quantity_produced'
            else:
                field = None
        if not hasattr(self, 'cleaned_data'):
            self.cleaned_data = {}
        super().add_error(field, error)


# =============================================================================
# GATE 4 VERTICAL SLICE FORMS (Slices A, B, C)
# =============================================================================

class StockAdjustmentForm(forms.ModelForm):
    """Slice A: Request a manual stock adjustment (requires separate Plant Manager approval)."""

    class Meta:
        model = StockAdjustment
        fields = ['product', 'location', 'quantity_delta', 'reason']

    def clean_quantity_delta(self):
        delta = self.cleaned_data.get('quantity_delta')
        if delta is None or delta == Decimal('0.0000'):
            raise ValidationError("Adjustment delta must be non-zero.")
        return delta


class BillOfMaterialForm(forms.ModelForm):
    """Slice A: BOM header form."""

    class Meta:
        model = BillOfMaterial
        fields = ['product', 'name', 'is_active']


class BaseBOMItemFormSet(forms.BaseInlineFormSet):
    """Slice A: Enforces ARCH-02 DAG cycle detection across submitted BOM items."""

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        if not self.instance or not getattr(self.instance, 'product_id', None):
            return
        parent_product = self.instance.product
        for form in self.forms:
            if not getattr(form, 'cleaned_data', None) or form.cleaned_data.get('DELETE'):
                continue
            component = form.cleaned_data.get('component')
            if component is not None:
                try:
                    assert_no_cycle(parent_product.pk, component.pk)
                except ValidationError as exc:
                    raise ValidationError(exc.messages if hasattr(exc, 'messages') else [str(exc)])


BOMItemFormSet = inlineformset_factory(
    BillOfMaterial,
    BOMItem,
    fields=['component', 'quantity_required'],
    extra=2,
    can_delete=True,
    formset=BaseBOMItemFormSet,
)


class PurchaseOrderForm(forms.ModelForm):
    """Slice B: Purchase order creation form (approval enforces maker-checker)."""

    class Meta:
        model = PurchaseOrder
        fields = ['supplier', 'notes']


class GRNReceiptForm(forms.Form):
    """Slice B: Goods Receipt Note form supporting partial receipts, over-delivery, and RTV quarantine."""

    purchase_order = forms.ModelChoiceField(
        queryset=PurchaseOrder.objects.all().order_by('-po_id'),
        required=False,
    )
    product = forms.ModelChoiceField(
        queryset=Product.objects.filter(product_type='RAW').order_by('name'),
    )
    accepted_quantity = forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal('0.0000'))
    rejected_quantity = forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal('0.0000'), initial=Decimal('0.0000'), required=False)
    price_per_unit = forms.DecimalField(max_digits=16, decimal_places=2, min_value=Decimal('0.00'))
    location = forms.CharField(max_length=255, initial='Main Warehouse')
    approve_over_delivery = forms.BooleanField(required=False)

    def clean(self):
        cleaned = super().clean()
        accepted = cleaned.get('accepted_quantity') or Decimal('0.0000')
        rejected = cleaned.get('rejected_quantity') or Decimal('0.0000')
        if accepted <= Decimal('0.0000') and rejected <= Decimal('0.0000'):
            raise ValidationError("Either accepted or rejected quantity must be greater than zero.")
        return cleaned


class ShopFloorConsumptionForm(forms.Form):
    """Slice C: Log incremental component consumption on an active Work Order."""

    component_id = forms.IntegerField(widget=forms.HiddenInput())
    quantity = forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal('0.0001'))


class ShopFloorCompleteForm(forms.Form):
    """Slice C: Complete an active Work Order and reconcile finished goods yield."""

    actual_quantity_produced = forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal('0.0000'))
    scrap_quantity = forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal('0.0000'), initial=Decimal('0.0000'), required=False)
    scrap_reason = forms.CharField(max_length=255, required=False)


# =============================================================================
# GATE 4 SLICE D FORMS (Sales, Dispatch, Invoicing, Payments, Credit Notes, Returns)
# =============================================================================

class SalesOrderCreateForm(forms.ModelForm):
    """Slice D: Customer Sales Order header form."""

    class Meta:
        model = SalesOrder
        fields = ['customer', 'invoicing_policy']


SalesOrderItemFormSet = inlineformset_factory(
    SalesOrder,
    SalesOrderItem,
    fields=['product', 'quantity_ordered', 'unit_price'],
    extra=2,
    can_delete=True,
)


class DispatchCreateForm(forms.ModelForm):
    """Slice D: Outbound shipment dispatch form requiring source_location."""

    class Meta:
        model = DispatchRecord
        fields = ['sales_order_item', 'quantity_dispatched', 'source_location', 'status']

    def clean(self):
        cleaned = super().clean()
        soi = cleaned.get('sales_order_item')
        if soi is not None:
            self.instance.product = soi.product
            if soi.sales_order_id:
                self.instance.customer = soi.sales_order.customer
        return cleaned


class InvoiceDraftUpdateForm(forms.ModelForm):
    """Slice D: Edit due_date / subtotal / tax_amount only while invoice is in DRAFT."""

    class Meta:
        model = SalesInvoice
        fields = ['due_date', 'subtotal', 'tax_amount']


class InvoicePaymentForm(forms.ModelForm):
    """Slice D: Record customer payment (posts RECEIPT/ACCOUNTS_RECEIVABLE, never REVENUE)."""

    class Meta:
        model = SalesInvoicePayments
        fields = ['amount', 'payment_method', 'reference_number']


class CreditNoteIssueForm(forms.Form):
    """Slice D: Issue a posted Credit Note against a posted Sales Invoice."""

    product = forms.ModelChoiceField(queryset=Product.objects.filter(product_type__in=['FINISHED', 'INTERMEDIATE']).order_by('name'))
    quantity = forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal('0.01'))
    unit_price = forms.DecimalField(max_digits=16, decimal_places=2, min_value=Decimal('0.00'))
    tax_rate = forms.DecimalField(max_digits=5, decimal_places=2, min_value=Decimal('0.00'), initial=Decimal('0.00'), required=False)
    reason = forms.CharField(max_length=255)


class ReturnCreateForm(forms.ModelForm):
    """Slice D: Customer RMA return form enforcing cumulative dispatch ceiling (FIN-08)."""

    class Meta:
        model = Return
        fields = ['dispatch', 'customer', 'quantity_returned', 'return_warehouse_location', 'reason_for_return', 'quality_control_status']


