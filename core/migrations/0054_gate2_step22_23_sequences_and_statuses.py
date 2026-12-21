import re
import django.db.models.deletion
from django.db import migrations, models
from django.db.models.functions import Trim, Upper


TRAILING_DIGITS_RE = re.compile(r'(\d+)$')
PO_YEAR_SEQ_RE = re.compile(r'^PO-(\d{4})-(\d+)$')


def _extract_trailing_int(code_val):
    if not code_val:
        return 0
    match = TRAILING_DIGITS_RE.search(str(code_val).strip())
    return int(match.group(1)) if match else 0


def seed_sequences_and_normalize_statuses(apps, schema_editor):
    DocumentSequence = apps.get_model('core', 'DocumentSequence')
    Supplier = apps.get_model('core', 'Supplier')
    Product = apps.get_model('core', 'Product')
    PurchaseOrder = apps.get_model('core', 'PurchaseOrder')
    ProcurementOrder = apps.get_model('core', 'ProcurementOrder')
    Employee = apps.get_model('core', 'Employee')
    WorkOrder = apps.get_model('core', 'WorkOrder')
    WorkOrderInstruction = apps.get_model('core', 'WorkOrderInstruction')
    MaterialVarianceRecord = apps.get_model('core', 'MaterialVarianceRecord')
    ProductionOrder = apps.get_model('core', 'ProductionOrder')
    ProductionOrderItem = apps.get_model('core', 'ProductionOrderItem')
    SalesOrder = apps.get_model('core', 'SalesOrder')
    DispatchRecord = apps.get_model('core', 'DispatchRecord')
    SalesInvoice = apps.get_model('core', 'SalesInvoice')
    CreditNote = apps.get_model('core', 'CreditNote')
    PurchaseInvoice = apps.get_model('core', 'PurchaseInvoice')
    Return = apps.get_model('core', 'Return')
    FinanceEntry = apps.get_model('core', 'FinanceEntry')

    def upsert_sequence(doc_type, prefix, max_seq):
        seq_obj, _ = DocumentSequence.objects.get_or_create(
            document_type=doc_type,
            defaults={'prefix': prefix, 'last_sequence': max_seq},
        )
        update_fields = []
        if seq_obj.last_sequence < max_seq:
            seq_obj.last_sequence = max_seq
            update_fields.append('last_sequence')
        if not seq_obj.prefix and prefix:
            seq_obj.prefix = prefix
            update_fields.append('prefix')
        if update_fields:
            seq_obj.save(update_fields=update_fields)

    # 1. Seed fixed-prefix / monotonically increasing DocumentSequence rows
    fixed_specs = [
        ('SUPPLIER', 'SUP', Supplier, 'supplier_code', 'SUP-'),
        ('EMPLOYEE', 'EMP', Employee, 'employee_code', 'EMP-'),
        ('WORK_ORDER', 'WOC', WorkOrder, 'work_order_code', 'WOC-'),
        ('MATERIAL_VARIANCE', 'MVR', MaterialVarianceRecord, 'variance_code', 'MVR-'),
        ('PRODUCTION_ORDER', 'POC', ProductionOrder, 'production_order_code', 'POC-'),
        ('DISPATCH_RECORD', 'DISP', DispatchRecord, 'dispatch_code', 'DISP-'),
        ('SALES_ORDER', 'SO', SalesOrder, 'order_number', 'SO-'),
        ('SALES_INVOICE', 'SINV', SalesInvoice, 'invoice_number', 'SINV-'),
        ('CREDIT_NOTE', 'CN', CreditNote, 'credit_note_number', 'CN-'),
        ('FINANCE_ENTRY', 'FE', FinanceEntry, 'entry_code', 'FE-'),
    ]
    for doc_type, prefix, model_cls, field_name, startswith_prefix in fixed_specs:
        max_seq = 0
        values = model_cls.objects.filter(
            **{f'{field_name}__startswith': startswith_prefix}
        ).values_list(field_name, flat=True)
        for val in values:
            max_seq = max(max_seq, _extract_trailing_int(val))
        if max_seq > 0 or DocumentSequence.objects.filter(document_type=doc_type).exists():
            upsert_sequence(doc_type, prefix, max_seq)

    # 2. Seed yearly PurchaseOrder sequences (PURCHASE_ORDER_YYYY -> PO-YYYY-NNNNN)
    po_max_by_year = {}
    for po_num in PurchaseOrder.objects.exclude(po_number='').values_list('po_number', flat=True):
        if not po_num:
            continue
        match = PO_YEAR_SEQ_RE.match(str(po_num).strip())
        if match:
            year_str, seq_str = match.group(1), match.group(2)
            po_max_by_year[year_str] = max(po_max_by_year.get(year_str, 0), int(seq_str))
    for year_str, max_seq in po_max_by_year.items():
        upsert_sequence(f'PURCHASE_ORDER_{year_str}', 'PO', max_seq)

    # 3. Seed Product SKU sequences per product_type (PRODUCT_RAW, PRODUCT_FINISHED, PRODUCT_INTERMEDIATE)
    product_prefix_map = {
        'RAW': 'RM',
        'FINISHED': 'FG',
        'INTERMEDIATE': 'INT',
    }
    for p_type, prefix in product_prefix_map.items():
        max_seq = 0
        skus = Product.objects.filter(
            product_type=p_type,
            sku__startswith=f'{prefix}-',
        ).values_list('sku', flat=True)
        for sku_val in skus:
            # Match decimal sequence suffixes while ignoring 6-char hex tokens containing A-F
            parts = str(sku_val).strip().split('-')
            if len(parts) >= 2 and parts[-1].isdigit():
                max_seq = max(max_seq, int(parts[-1]))
        if max_seq > 0:
            upsert_sequence(f'PRODUCT_{p_type}', prefix, max_seq)

    # 4. Normalize lowercase / mixed-case status values to canonical uppercase TextChoices (ARCH-04)
    for old in ['draft', 'approved', 'partially_dispatched', 'completed', 'cancelled']:
        SalesOrder.objects.filter(status=old).update(status=old.upper())
    SalesOrder.objects.exclude(status=Upper(Trim('status'))).update(status=Upper(Trim('status')))

    for old in ['pending', 'shipped', 'delivered', 'cancelled']:
        DispatchRecord.objects.filter(status=old).update(status=old.upper())
    DispatchRecord.objects.exclude(status=Upper(Trim('status'))).update(status=Upper(Trim('status')))

    # Clean up legacy mixed-case SalesInvoice status values if present
    SalesInvoice.objects.filter(status='Unpaid').update(status='POSTED')
    SalesInvoice.objects.filter(status='Partial').update(status='PARTIALLY_PAID')

    for model_cls, field_name in [
        (PurchaseOrder, 'status'),
        (ProcurementOrder, 'status'),
        (WorkOrder, 'status'),
        (WorkOrderInstruction, 'status'),
        (ProductionOrder, 'status'),
        (ProductionOrderItem, 'resolution_status'),
        (SalesInvoice, 'status'),
        (CreditNote, 'status'),
        (PurchaseInvoice, 'status'),
        (Return, 'quality_control_status'),
    ]:
        model_cls.objects.filter(**{f'{field_name}__isnull': False}).exclude(
            **{field_name: Upper(Trim(field_name))}
        ).update(**{field_name: Upper(Trim(field_name))})


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0053_gate2_step21_inventory_invariants'),
    ]

    operations = [
        migrations.RunPython(
            seed_sequences_and_normalize_statuses,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name='dispatchrecord',
            name='sales_order_item',
            field=models.ForeignKey(
                help_text='Only active, non-completed sales order items can be selected for dispatch.',
                limit_choices_to={'sales_order__status__in': ['DRAFT', 'APPROVED', 'PARTIALLY_DISPATCHED']},
                on_delete=django.db.models.deletion.PROTECT,
                related_name='dispatch_records',
                to='core.salesorderitem',
            ),
        ),
        migrations.AlterField(
            model_name='dispatchrecord',
            name='status',
            field=models.CharField(
                choices=[
                    ('PENDING', 'Pending / Preparing'),
                    ('SHIPPED', 'Shipped / In Transit'),
                    ('DELIVERED', 'Delivered'),
                    ('CANCELLED', 'Cancelled'),
                ],
                db_index=True,
                default='PENDING',
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name='salesorder',
            name='status',
            field=models.CharField(
                choices=[
                    ('DRAFT', 'Draft'),
                    ('APPROVED', 'Approved (Pending Fulfillment)'),
                    ('PARTIALLY_DISPATCHED', 'Partially Dispatched'),
                    ('COMPLETED', 'Completed'),
                    ('CANCELLED', 'Cancelled'),
                ],
                db_index=True,
                default='DRAFT',
                editable=False,
                help_text='Automated state machine based on items and dispatch progress.',
                max_length=25,
            ),
        ),
    ]
