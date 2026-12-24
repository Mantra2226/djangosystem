from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required, permission_required
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.http import JsonResponse, HttpResponse
from django.core.exceptions import ValidationError
from .models import (
    DispatchRecord, ProcurementOrder, Product, Supplier, Inventory, 
    ProductionOrder, SalesInvoice, Return, MaterialVarianceRecord, FinanceEntry, 
    Employee, Customer, WorkOrder, WorkOrderInstruction, SalesOrder,
    PurchaseOrder, WorkOrderMaterialLine, StockTransaction, BillOfMaterial, BOMItem,
    CreditNote, CreditNoteLine, SalesInvoiceLine, SalesInvoicePayments
)

@login_required
def home(request):
    return render(request, "core/home.html")

@login_required
def index(request):
    return render(request, 'core/index.html')


def generate_work_order_instructions(work_order):
    """
    Populates standard 4-step process instruction blueprints for a newly created WorkOrder
    if no custom instructions currently exist.
    """
    if not work_order or not work_order.pk:
        return

    from .models import WorkOrderInstruction

    if work_order.instructions.exists():
        return

    is_packaging = (work_order.category == 'PACKAGING') or (
        work_order.product and work_order.product.product_type == 'FINISHED'
    )

    if is_packaging:
        default_steps = [
            (1, "Line Prep & Staging", "Packaging Line #1", "Inspect container cleanliness & verify bulk source batch availability.", 15),
            (2, "Container Filling", "Volumetric Filling Station", "Fill discrete containers to target unit pack count.", 45),
            (3, "Sealing & Labeling", "Automated Capper / Labeler", "Cap, seal, and apply product barcode labels to filled containers.", 30),
            (4, "Palletizing & Warehouse Transfer", "Pallet Wrapper", "Palletize finished goods and transfer to warehouse inventory.", 20),
        ]
    else:
        # PRODUCTION / Bulk Mixing
        default_steps = [
            (1, "Vessel Setup & Cleanliness Check", "Mixing Vessel A", "Verify vessel cleanliness, valve seals, and raw material staging.", 15),
            (2, "Raw Material Component Charge", "Raw Component Hopper", "Charge raw material components into mixing vessel per active BOM recipe.", 30),
            (3, "Agitation & Thermal Reaction Processing", "High-Shear Agitator", "Run agitation and thermal processing to target viscosity and homogeneity.", 60),
            (4, "QA Viscosity Sampling & Bulk Transfer", "Bulk Holding Tank", "Perform QA viscosity sampling and transfer bulk yield to holding tank.", 30),
        ]

    for step_num, step_name, machine, text, est_minutes in default_steps:
        WorkOrderInstruction.objects.get_or_create(
            work_order=work_order,
            step_number=step_num,
            defaults={
                'product': work_order.product,
                'step_name': step_name,
                'machine': machine,
                'instruction_text': text,
                'estimated_time_minutes': est_minutes,
                'status': 'IN_PROGRESS'
            }
        )


@permission_required('core.view_procurementorder', raise_exception=True)
def po_products_json(request):
    """
    JSON endpoint used by the ProcurementOrder admin form's client-side JS.

    Returns the list of products linked to a given Purchase Order so the
    product <select> dropdown can be dynamically filtered in real time as
    soon as the operator picks a PO from the autocomplete widget.

    URL: /admin/core/procurementorder/po-products/?po_id=<int>
    Response: { "products": [ {"id": <int>, "name": "<str>"}, ... ] }
    """
    po_id = request.GET.get("po_id")

    if not po_id:
        # No PO specified — return empty list; JS will show placeholder text
        return JsonResponse({"products": []})

    # Look up the PO and collect the raw-material products on its line items
    po = PurchaseOrder.objects.filter(pk=po_id).first()
    if not po:
        return JsonResponse({"products": []})

    # Fetch only the products actually listed on this PO's items
    products = (
        Product.objects
        .filter(po_items__purchase_order=po)
        .distinct()
        .values("product_id", "name", "sku")
    )

    product_list = [
        {
            "id":   p["product_id"],
            # Include SKU so operators can identify items at a glance
            "name": f"{p['name']} ({p['sku']})" if p["sku"] else p["name"],
        }
        for p in products
    ]

    return JsonResponse({"products": product_list})


@require_POST
@permission_required('core.can_resolve_shortage', raise_exception=True)
def mrp_resolve_action(request):
    """
    HTTP Handler for executing tailored MRP resolution pathways from Admin/Dashboard.
    Enforces strict POST-only requests with CSRF validation and object permissions.
    """
    from django.urls import reverse
    from django.shortcuts import redirect
    from .models import ProductionOrder, ProcurementOrder
    from .services import (
        resolve_raw_autodraft_po,
        resolve_raw_direct_procurement,
        resolve_raw_hold_inbound,
        resolve_intermediate_build,
        resolve_intermediate_hold_active,
        resolve_intermediate_partial_batch
    )

    params = request.POST

    po_id = params.get('production_order_id')
    component_id = params.get('component_id')
    shortfall_qty = params.get('shortfall_qty', '0.00')
    action = params.get('resolution_action')
    max_producible = params.get('max_producible', '0.00')

    po = ProductionOrder.objects.filter(pk=po_id).first()
    if not po:
        messages.error(request, "Production order not found.")
        return redirect(request.META.get('HTTP_REFERER', '/admin/'))

    try:
        if action == 'raw_autodraft_po':
            new_po = resolve_raw_autodraft_po(po, component_id, shortfall_qty)
            po.refresh_from_db()
            messages.success(
                request,
                f"Auto-drafted Purchase Order #{new_po.po_number}. "
                f"Please review details below and click Save to confirm and send to supplier."
            )
            return redirect(reverse('admin:core_purchaseorder_change', args=[new_po.pk]))

        elif action == 'raw_direct_procurement':
            proc = resolve_raw_direct_procurement(po, component_id, shortfall_qty)
            po.refresh_from_db()
            messages.success(
                request,
                f"Spawned Fast-Track Procurement Order #{proc.procurement_order_id}. "
                f"Please review and save."
            )
            return redirect(reverse('admin:core_procurementorder_change', args=[proc.pk]))

        elif action == 'raw_hold_inbound':
            inbound_po_id = params.get('inbound_po_id')
            resolve_raw_hold_inbound(po, component_id, inbound_po=inbound_po_id)
            po.refresh_from_db()
            messages.info(request, "Shortage bound to incoming Purchase Order delivery.")
            return redirect(reverse('admin:core_productionorder_change', args=[po.pk]))

        elif action == 'intermediate_build':
            wo, child_po = resolve_intermediate_build(po, component_id, shortfall_qty)
            po.refresh_from_db()
            messages.success(
                request,
                f"Spawned Sub-Assembly Work Order #{wo.work_order_code or wo.pk} (Production Run #{child_po.production_order_code or child_po.pk}). "
                f"Please review specifications and click Start Production."
            )
            return redirect(reverse('admin:core_workorder_change', args=[wo.pk]))

        elif action == 'intermediate_hold_active':
            active_po_id = params.get('active_po_id')
            resolve_intermediate_hold_active(po, component_id, active_po=active_po_id)
            po.refresh_from_db()
            messages.info(request, "Linked order to active intermediate shop floor run.")
            return redirect(reverse('admin:core_productionorder_change', args=[po.pk]))

        elif action in ['batch_downscale', 'intermediate_partial_batch']:
            if component_id:
                from .services import resolve_batch_downscale
                resolve_batch_downscale(po, component_id)
            else:
                resolve_intermediate_partial_batch(po, max_producible)
            po.refresh_from_db()
            messages.success(request, f"Down-scaled production batch target to {po.quantity} units based on available stock.")
            return redirect(reverse('admin:core_productionorder_change', args=[po.pk]))

        elif action == 'item_override':
            notes = params.get('notes') or f"Authorized override by {request.user.username}"
            from .services import resolve_item_override
            resolve_item_override(po, component_id, user=request.user, notes=notes)
            po.refresh_from_db()
            messages.success(request, "Authorized shortage override for component.")
            return redirect(reverse('admin:core_productionorder_change', args=[po.pk]))

        else:
            messages.warning(request, "Unknown resolution action.")
            return redirect(reverse('admin:core_productionorder_change', args=[po.pk]))

    except Exception as e:
        messages.error(request, f"MRP Resolution Error: {str(e)}")
        return redirect(reverse('admin:core_productionorder_change', args=[po.pk]))


@permission_required('core.view_financial_reports', raise_exception=True)
def reports_dashboard_view(request):
    """
    Executive Reporting Analytics Dashboard.
    Provides consolidated operational metrics across Financial P&L, COGM, Yield/Scrap, 
    Inventory Health/OTIF, and Accounts Receivable/Payable Aging.
    """
    from datetime import datetime
    from .reports import (
        get_profit_and_loss_summary,
        get_cogm_report,
        get_production_yield_and_scrap_report,
        get_inventory_health_and_otif_report,
        get_ar_ap_aging_report
    )

    start_date_str = request.GET.get('start_date')
    end_date_str = request.GET.get('end_date')

    start_date = None
    end_date = None

    if start_date_str:
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    if end_date_str:
        try:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    pnl = get_profit_and_loss_summary(start_date, end_date)
    cogm = get_cogm_report(start_date, end_date)
    yield_scrap = get_production_yield_and_scrap_report(start_date, end_date)
    inventory_otif = get_inventory_health_and_otif_report()
    aging = get_ar_ap_aging_report()

    context = {
        'start_date': start_date_str or '',
        'end_date': end_date_str or '',
        'pnl': pnl,
        'cogm': cogm,
        'yield_scrap': yield_scrap,
        'inventory_otif': inventory_otif,
        'ar_aging': aging['ar_aging'],
        'ap_aging': aging['ap_aging'],
    }
    return render(request, 'core/reports_dashboard.html', context)


@permission_required('core.view_financial_reports', raise_exception=True)
def export_financial_analytics_excel(request):
    """
    Dual-Stream Executive Dashboard Export: Financial Analytics (.xlsx)
    Includes:
    - Tab 1: P&L Summary (Revenue, COGS, Gross Profit, Operating Expenses, Net Income)
    - Tab 2: Sales Invoices (Itemized invoices with subtotal, tax, paid, remaining balance)
    - Tab 3: COGS Dispatches (Delivered dispatch records reconciled with P&L COGS headline)
    """
    from datetime import datetime
    from decimal import Decimal
    from .reports import get_profit_and_loss_summary
    from .services.excel_export_service import build_multi_sheet_workbook

    start_date_str = request.GET.get('start_date')
    end_date_str = request.GET.get('end_date')

    start_date = None
    end_date = None

    if start_date_str:
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    if end_date_str:
        try:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    pnl = get_profit_and_loss_summary(start_date, end_date)

    # Sheet 1: P&L Summary
    sheet1_rows = [
        ['Sales Invoice Revenue', pnl['sales_revenue'], 'Revenue from issued customer sales invoices'],
        ['Other Operating Income', pnl['total_revenue'] - pnl['sales_revenue'], 'Financial ledger income entries'],
        ['Total Revenue', pnl['total_revenue'], 'Gross revenue inflow'],
        ['Cost of Goods Sold (COGS)', pnl['cogs'], 'Evaluated cost of delivered product dispatches'],
        ['Gross Profit', pnl['gross_profit'], 'Total Revenue minus Cost of Goods Sold'],
        ['Gross Margin Rate', f"{pnl['gross_margin_pct']}%", 'Gross Profit as a percentage of Total Revenue'],
        ['Operating Expenses', pnl['operating_expenses'], 'Operating ledger expenses'],
        ['Net Operating Income', pnl['net_income'], 'Gross Profit minus Operating Expenses'],
    ]
    sheet1 = {
        'title': 'P&L Summary',
        'headers': ['Financial Statement Line', 'Amount (KSh)', 'Classification / Notes'],
        'formats': ['text', 'currency', 'text'],
        'rows': sheet1_rows
    }

    # Sheet 2: Sales Invoices
    inv_qs = SalesInvoice.objects.all().select_related('customer', 'sales_order')
    if start_date:
        inv_qs = inv_qs.filter(invoice_date__gte=start_date)
    if end_date:
        inv_qs = inv_qs.filter(invoice_date__lte=end_date)
    inv_qs = inv_qs.order_by('-invoice_date')

    sheet2_rows = []
    for inv in inv_qs:
        cust_name = inv.customer.customer_name if inv.customer else 'N/A'
        so_num = inv.sales_order.order_number if inv.sales_order else '-'
        sheet2_rows.append([
            inv.invoice_number,
            cust_name,
            so_num,
            inv.get_status_display(),
            inv.invoice_date,
            inv.due_date,
            inv.subtotal,
            inv.tax_amount,
            inv.total_amount,
            inv.total_paid,
            inv.remaining_balance,
        ])
    sheet2 = {
        'title': 'Sales Invoices',
        'headers': ['Invoice #', 'Customer', 'Sales Order', 'Status', 'Invoice Date', 'Due Date', 'Subtotal (KSh)', 'Tax (KSh)', 'Total (KSh)', 'Total Paid (KSh)', 'Remaining Balance (KSh)'],
        'formats': ['text', 'text', 'text', 'text', 'date', 'date', 'currency', 'currency', 'currency', 'currency', 'currency'],
        'rows': sheet2_rows
    }

    # Sheet 3: COGS Dispatches (Itemized lines strictly reconciled with P&L COGS)
    disp_qs = DispatchRecord.objects.filter(status='DELIVERED').select_related('customer', 'product', 'sales_order_item__sales_order')
    if start_date:
        disp_qs = disp_qs.filter(dispatch_date__gte=start_date)
    if end_date:
        disp_qs = disp_qs.filter(dispatch_date__lte=end_date)
    disp_qs = disp_qs.order_by('-dispatch_date')

    sheet3_rows = []
    for disp in disp_qs:
        cust_name = disp.customer.customer_name if disp.customer else (disp.sales_order_item.sales_order.customer.customer_name if (disp.sales_order_item and disp.sales_order_item.sales_order and disp.sales_order_item.sales_order.customer) else 'N/A')
        so_num = disp.sales_order_item.sales_order.order_number if (disp.sales_order_item and disp.sales_order_item.sales_order) else '-'
        prod_name = disp.product.name if disp.product else 'N/A'
        sku = disp.product.sku if disp.product else '-'
        
        inv = disp.product.stock.first() if disp.product else None
        prod_cost = inv.unit_cost if (inv and inv.unit_cost) else Decimal('0.00')
        line_cogs = ((disp.quantity_dispatched or Decimal('0.00')) * prod_cost).quantize(Decimal('0.01'))

        sheet3_rows.append([
            disp.dispatch_code or f"DISP-{disp.dispatch_id}",
            cust_name,
            so_num,
            prod_name,
            sku,
            disp.quantity_dispatched,
            prod_cost,
            line_cogs,
            disp.dispatch_date,
            disp.delivery_date,
        ])
    sheet3 = {
        'title': 'COGS Dispatches',
        'headers': ['Dispatch Code', 'Customer', 'Sales Order', 'Product', 'SKU', 'Quantity Dispatched', 'Unit Cost (KSh)', 'COGS Line Valuation (KSh)', 'Dispatch Date', 'Delivery Date'],
        'formats': ['text', 'text', 'text', 'text', 'text', 'decimal', 'currency', 'currency', 'date', 'date'],
        'rows': sheet3_rows
    }

    sheets = [sheet1, sheet2, sheet3]
    if request.GET.get('preview') == '1':
        from .services.excel_export_service import serialize_sheets_for_preview
        from django.utils import timezone
        return JsonResponse({
            'stream': 'financial',
            'stream_title': 'Financial Analytics Workbook',
            'filename': f"financial_analytics_{timezone.now().strftime('%Y-%m-%d')}.xlsx",
            'sheets': serialize_sheets_for_preview(sheets),
            'start_date': start_date_str or '',
            'end_date': end_date_str or '',
        })

    return build_multi_sheet_workbook(sheets, filename_prefix='financial_analytics')


@permission_required('core.view_financial_reports', raise_exception=True)
def export_shopfloor_analytics_excel(request):
    """
    Dual-Stream Executive Dashboard Export: Shop-Floor Analytics (.xlsx)
    Includes:
    - Tab 1: Completed Builds (Work Orders completed in range, cycle dates, output)
    - Tab 2: Material Variances & Scrap (Component over/under consumption and financial impact)
    - Tab 3: Low-Stock Buffer Alerts (Inventory items <= 10 units with reorder thresholds)
    """
    from datetime import datetime
    from decimal import Decimal
    from .services.excel_export_service import build_multi_sheet_workbook

    start_date_str = request.GET.get('start_date')
    end_date_str = request.GET.get('end_date')

    start_date = None
    end_date = None

    if start_date_str:
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    if end_date_str:
        try:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    # Sheet 1: Completed Builds
    wo_qs = WorkOrder.objects.filter(status='COMPLETED').select_related('product', 'bill_of_material')
    if start_date:
        wo_qs = wo_qs.filter(production_start_date__gte=start_date)
    if end_date:
        wo_qs = wo_qs.filter(production_start_date__lte=end_date)
    wo_qs = wo_qs.order_by('-production_start_date')

    sheet1_rows = []
    for wo in wo_qs:
        prod_name = wo.product.name if wo.product else 'N/A'
        sheet1_rows.append([
            wo.work_order_code,
            prod_name,
            wo.get_category_display(),
            wo.target_quantity,
            wo.actual_quantity_produced if wo.actual_quantity_produced is not None else wo.quantity_produced,
            wo.scrap_quantity or Decimal('0.00'),
            wo.get_status_display(),
            wo.production_start_date,
            wo.production_end_date,
        ])
    sheet1 = {
        'title': 'Completed Builds',
        'headers': ['Work Order #', 'Product', 'Category', 'Target Quantity', 'Actual Output', 'Scrap Quantity', 'Status', 'Start Date', 'Completion Date'],
        'formats': ['text', 'text', 'text', 'decimal', 'decimal', 'decimal', 'text', 'date', 'datetime'],
        'rows': sheet1_rows
    }

    # Sheet 2: Material Variances & Scrap
    mvr_qs = MaterialVarianceRecord.objects.all().select_related('work_order', 'product')
    if start_date:
        mvr_qs = mvr_qs.filter(recorded_at__gte=start_date)
    if end_date:
        mvr_qs = mvr_qs.filter(recorded_at__lte=end_date)
    mvr_qs = mvr_qs.order_by('-recorded_at')

    sheet2_rows = []
    for mvr in mvr_qs:
        wo_code = mvr.work_order.work_order_code if mvr.work_order else '-'
        comp_name = mvr.product.name if mvr.product else 'N/A'
        sku = mvr.product.sku if mvr.product else '-'
        sheet2_rows.append([
            mvr.variance_code,
            wo_code,
            comp_name,
            sku,
            mvr.quantity_expected,
            mvr.quantity_actual,
            mvr.quantity_variance,
            mvr.unit_cost,
            mvr.financial_impact,
            mvr.get_variance_classification_display(),
            mvr.efficiency_rate,
            mvr.recorded_at,
        ])
    sheet2 = {
        'title': 'Material Variances',
        'headers': ['Variance Code', 'Work Order #', 'Component', 'SKU', 'Expected Qty', 'Actual Qty', 'Variance Qty', 'Unit Cost (KSh)', 'Variance Cost (KSh)', 'Classification', 'Efficiency Rate %', 'Recorded Timestamp'],
        'formats': ['text', 'text', 'text', 'text', 'decimal', 'decimal', 'decimal', 'currency', 'currency', 'text', 'decimal', 'datetime'],
        'rows': sheet2_rows
    }

    # Sheet 3: Low-Stock Buffer Alerts
    inv_qs = Inventory.objects.filter(quantity_available__lte=10).select_related('product', 'product__supplier').order_by('quantity_available')

    sheet3_rows = []
    reorder_threshold = Decimal('10.00')
    for inv in inv_qs:
        prod_name = inv.product.name if inv.product else 'N/A'
        sku = inv.product.sku if inv.product else '-'
        cat = inv.product.category if (inv.product and inv.product.category) else '-'
        supp_name = inv.product.supplier.name if (inv.product and inv.product.supplier) else 'N/A'
        avail = inv.quantity_available or Decimal('0.00')
        deficit = max(Decimal('0.00'), reorder_threshold - avail)
        val = (avail * (inv.unit_cost or Decimal('0.00'))).quantize(Decimal('0.01'))

        sheet3_rows.append([
            prod_name,
            sku,
            cat,
            avail,
            inv.quantity_allocated or Decimal('0.00'),
            reorder_threshold,
            deficit,
            inv.unit_cost or Decimal('0.00'),
            val,
            inv.location,
            supp_name,
        ])
    sheet3 = {
        'title': 'Low-Stock Alerts',
        'headers': ['Product Name', 'SKU', 'Category', 'Available Stock', 'Allocated Stock', 'Reorder Threshold', 'Stock Deficit', 'Unit Cost (KSh)', 'Total Valuation (KSh)', 'Location', 'Supplier'],
        'formats': ['text', 'text', 'text', 'decimal', 'decimal', 'decimal', 'decimal', 'currency', 'currency', 'text', 'text'],
        'rows': sheet3_rows
    }

    sheets = [sheet1, sheet2, sheet3]
    if request.GET.get('preview') == '1':
        from .services.excel_export_service import serialize_sheets_for_preview
        from django.utils import timezone
        return JsonResponse({
            'stream': 'shopfloor',
            'stream_title': 'Shop-Floor Analytics Workbook',
            'filename': f"shopfloor_analytics_{timezone.now().strftime('%Y-%m-%d')}.xlsx",
            'sheets': serialize_sheets_for_preview(sheets),
            'start_date': start_date_str or '',
            'end_date': end_date_str or '',
        })

    return build_multi_sheet_workbook(sheets, filename_prefix='shopfloor_analytics')


# =============================================================================
# SHOP-FLOOR REAL-TIME DRF VIEWSETS
# =============================================================================

from decimal import Decimal
from django.db import transaction
from django.utils import timezone
from rest_framework import viewsets, mixins, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.decorators import action
from rest_framework.response import Response
from .permissions import (
    IsProductionSupervisor,
    IsShopFloorOperatorOrSupervisor,
    IsWorkOrderActiveForLogging,
    IsSalesOrBillingStaff
)
from .serializers import (
    MaterialLogSerializer,
    MaterialLineDRFSerializer,
    WorkOrderDetailDRFSerializer,
    WorkOrderCompletionSerializer,
    SalesOrderSerializer,
    SalesInvoiceSerializer,
    CreditNoteSerializer,
    SalesInvoicePaymentPayloadSerializer,
    CreditNoteCreatePayloadSerializer,
    CustomerSerializer,
    BulkPaymentAllocationPayloadSerializer,
    InvoiceAllocationItemSerializer,
    BulkPaymentAllocationResponseSerializer
)
from .utils.pdf_generator import generate_invoice_pdf, generate_credit_note_pdf


class WorkOrderViewSet(mixins.ListModelMixin,
                       mixins.RetrieveModelMixin,
                       viewsets.GenericViewSet):
    """
    DRF ViewSet for Work Order management and real-time shop-floor operational logging.
    """
    serializer_class = WorkOrderDetailDRFSerializer
    pagination_class = None

    def get_queryset(self):
        queryset = WorkOrder.objects.select_related(
            'product', 'bill_of_material', 'parent_work_order'
        ).prefetch_related('material_lines__component', 'employee')
        status_param = self.request.query_params.get('status')
        if status_param:
            queryset = queryset.filter(status=status_param)
        category_param = self.request.query_params.get('category')
        if category_param:
            queryset = queryset.filter(category=category_param)
        return queryset

    def get_permissions(self):
        """
        Applies role-based permissions and lifecycle object guards based on action.
        """
        if self.action in ['start_production', 'resolve_shortage', 'complete_order']:
            permission_classes = [IsProductionSupervisor]
        elif self.action == 'log_material':
            permission_classes = [IsShopFloorOperatorOrSupervisor, IsWorkOrderActiveForLogging]
        else:
            permission_classes = [IsShopFloorOperatorOrSupervisor]
        return [permission() for permission in permission_classes]

    @action(detail=True, methods=['post'], url_path='log-material')
    def log_material(self, request, pk=None):
        """
        Shop Floor Operator endpoint for logging actual consumed material on active Work Orders.
        Executes Phase 2 incremental delta deductions against warehouse inventory under row locks.
        """
        work_order = self.get_object()  # Enforces IsWorkOrderActiveForLogging object permission
        serializer = MaterialLogSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        component_id = serializer.validated_data['component_id']
        quantity_actual = serializer.validated_data['quantity_actual']

        with transaction.atomic():
            line = WorkOrderMaterialLine.objects.select_for_update().filter(
                work_order=work_order,
                component_id=component_id
            ).first()

            if not line:
                return Response(
                    {"error": f"Material line for component ID {component_id} not found on Work Order #{work_order.pk}."},
                    status=status.HTTP_404_NOT_FOUND
                )

            deducted = line.deducted_quantity or Decimal('0.00')
            if quantity_actual < deducted:
                is_supervisor = request.user.is_superuser or request.user.groups.filter(name='Production Supervisor').exists()
                if not is_supervisor:
                    return Response(
                        {"detail": "Decreasing logged quantity below already deducted stock requires supervisor authorization."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

            delta = quantity_actual - deducted

            if delta != Decimal('0.00'):
                from core.services import stock
                target_location = work_order.source_location or 'Main Warehouse'
                wo_ref = work_order.work_order_code or f"WO-{work_order.pk}"
                try:
                    if delta > Decimal('0.00'):
                        notes = f"Shop-Floor API consumption: deducted {delta} units for Work Order #{work_order.pk} ({line.component.name})"
                        stock.consume_reserved(
                            line.component,
                            target_location,
                            delta,
                            reference=wo_ref,
                            work_order=work_order,
                            notes=notes,
                        )
                    else:
                        refund = abs(delta)
                        notes = f"Shop-Floor API consumption: refunded {refund} units for Work Order #{work_order.pk} ({line.component.name})"
                        stock.adjust(
                            line.component,
                            target_location,
                            refund,
                            reference=wo_ref,
                            work_order=work_order,
                            notes=notes,
                        )
                except stock.InsufficientStock as exc:
                    return Response(
                        {"detail": str(exc)},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                line.deducted_quantity = (line.deducted_quantity or Decimal('0.00')) + delta

            line.quantity_actual = quantity_actual
            line.save()

        line.refresh_from_db()
        return Response(MaterialLineDRFSerializer(line).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='start-production')
    def start_production(self, request, pk=None):
        """
        Production Supervisor endpoint for moving DRAFT / ON_HOLD_SHORTAGE orders to IN_PROGRESS.
        Validates BOM readiness and allocates warehouse stock.
        """
        work_order = self.get_object()
        try:
            success, message = work_order.start_production()
            work_order.refresh_from_db()
            response_data = {
                'status': 'success' if success else 'shortage_detected',
                'message': message,
                'work_order': WorkOrderDetailDRFSerializer(work_order).data
            }
            return Response(response_data, status=status.HTTP_200_OK if success else status.HTTP_400_BAD_REQUEST)
        except ValidationError as e:
            error_msg = e.messages if hasattr(e, 'messages') else (e.message_dict if hasattr(e, 'message_dict') else str(e))
            return Response({'error': error_msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='resolve-shortage')
    def resolve_shortage(self, request, pk=None):
        """
        Production Supervisor endpoint for executing interactive shortage resolution pathways.
        Supported choices: TOP_UP_BULK, DOWNSCALE_TARGET, HOLD_FOR_EXISTING.
        """
        work_order = self.get_object()
        choice = request.data.get('choice')
        valid_choices = ['TOP_UP_BULK', 'HOLD_FOR_EXISTING', 'DOWNSCALE_TARGET']
        if choice not in valid_choices:
            return Response(
                {'error': f"Invalid resolution choice '{choice}'. Must be one of {valid_choices}."},
                status=status.HTTP_400_BAD_REQUEST
            )

        existing_bulk_wo_id = request.data.get('existing_bulk_wo_id')
        try:
            work_order.resolve_bulk_shortage(choice, existing_bulk_wo_id=existing_bulk_wo_id)
            work_order.refresh_from_db()
            return Response({
                'status': 'success',
                'message': f"Successfully executed shortage resolution '{choice}' for Work Order #{work_order.work_order_code or work_order.pk}.",
                'work_order': WorkOrderDetailDRFSerializer(work_order).data
            }, status=status.HTTP_200_OK)
        except ValidationError as e:
            error_msg = e.messages if hasattr(e, 'messages') else (e.message_dict if hasattr(e, 'message_dict') else str(e))
            return Response({'error': error_msg}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='complete-order')
    def complete_order(self, request, pk=None):
        """
        Production Supervisor endpoint for completing an active Work Order.
        Triggers Phase 3 stock reconciliation and releases unconsumed allocations.
        """
        work_order = self.get_object()
        current_status = work_order.status or ''
        if current_status != 'IN_PROGRESS':
            return Response(
                {'error': f"Cannot complete Work Order #{work_order.pk}: current status is '{work_order.status}'. Only 'IN_PROGRESS' orders can be completed."},
                status=status.HTTP_400_BAD_REQUEST
            )

        serializer = WorkOrderCompletionSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                work_order.instructions.filter(status='IN_PROGRESS').update(status='COMPLETED')
                work_order.actual_quantity_produced = serializer.validated_data['actual_quantity_produced']
                work_order.scrap_quantity = serializer.validated_data.get('scrap_quantity', Decimal('0.00'))
                scrap_reason = serializer.validated_data.get('scrap_reason', '')
                if scrap_reason:
                    work_order.scrap_reason = scrap_reason
                work_order.status = 'COMPLETED'
                if not work_order.production_end_date:
                    work_order.production_end_date = timezone.now()
                work_order.save(update_fields=[
                    'status', 'production_end_date', 'actual_quantity_produced',
                    'scrap_quantity', 'scrap_reason'
                ])
                work_order.process_inventory()

            work_order.refresh_from_db()
            return Response({
                'status': 'success',
                'message': f"Work Order #{work_order.work_order_code or work_order.pk} completed successfully.",
                'work_order': WorkOrderDetailDRFSerializer(work_order).data
            }, status=status.HTTP_200_OK)
        except ValidationError as e:
            error_msg = e.messages if hasattr(e, 'messages') else (e.message_dict if hasattr(e, 'message_dict') else str(e))
            return Response({'error': error_msg}, status=status.HTTP_400_BAD_REQUEST)


# =============================================================================
# ORDER-TO-CASH (O2C) / BILLING SUBSYSTEM DRF VIEWSETS (MILESTONE 3)
# =============================================================================

class SalesOrderViewSet(viewsets.ModelViewSet):
    """
    DRF ViewSet for Sales Orders in the Order-to-Cash lifecycle.
    """
    serializer_class = SalesOrderSerializer
    permission_classes = [IsAuthenticated, IsSalesOrBillingStaff]

    def get_queryset(self):
        queryset = SalesOrder.objects.select_related('customer').prefetch_related('items__product').order_by('-id')
        status_param = self.request.query_params.get('status')
        if status_param:
            queryset = queryset.filter(status=status_param)
        customer_param = self.request.query_params.get('customer')
        if customer_param:
            queryset = queryset.filter(customer_id=customer_param)
        invoicing_policy_param = self.request.query_params.get('invoicing_policy')
        if invoicing_policy_param:
            queryset = queryset.filter(invoicing_policy=invoicing_policy_param)
        return queryset

    @action(detail=True, methods=['post'], url_path='confirm')
    def confirm(self, request, pk=None):
        """
        Confirms the Sales Order and creates an upfront commercial invoice if ORDER_BASED.
        """
        sales_order = self.get_object()
        try:
            invoice = sales_order.confirm_and_generate_invoice()
            sales_order.refresh_from_db()
            response_data = {
                'sales_order': SalesOrderSerializer(sales_order).data,
                'invoice': SalesInvoiceSerializer(invoice).data if invoice else None
            }
            return Response(response_data, status=status.HTTP_200_OK)
        except ValidationError as e:
            error_msg = e.messages if hasattr(e, 'messages') else (e.message_dict if hasattr(e, 'message_dict') else str(e))
            return Response({'error': error_msg}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)


class SalesInvoiceViewSet(viewsets.ReadOnlyModelViewSet):
    """
    DRF ViewSet for Commercial Sales Invoices.
    """
    serializer_class = SalesInvoiceSerializer
    permission_classes = [IsAuthenticated, IsSalesOrBillingStaff]
    pagination_class = None

    def get_queryset(self):
        queryset = SalesInvoice.objects.select_related(
            'customer', 'sales_order', 'dispatch'
        ).prefetch_related('lines__product', 'sales_payments').order_by('-invoice_id')
        status_param = self.request.query_params.get('status')
        if status_param:
            queryset = queryset.filter(status=status_param)
        customer_param = self.request.query_params.get('customer')
        if customer_param:
            queryset = queryset.filter(customer_id=customer_param)
        sales_order_param = self.request.query_params.get('sales_order')
        if sales_order_param:
            queryset = queryset.filter(sales_order_id=sales_order_param)
        return queryset

    @action(detail=True, methods=['post'], url_path='record-payment')
    def record_payment(self, request, pk=None):
        """
        Records a customer payment against the sales invoice.
        Updates payment status and writes General Ledger revenue entry.
        """
        invoice = self.get_object()
        serializer = SalesInvoicePaymentPayloadSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        amount = serializer.validated_data['amount']
        payment_method = serializer.validated_data.get('payment_method', 'BANK_TRANSFER')
        reference = serializer.validated_data.get('reference', '')

        # Map API choices to model choices ('CASH', 'CARD', 'TRANSFER')
        method_map = {
            'BANK_TRANSFER': 'TRANSFER',
            'CREDIT_CARD': 'CARD',
            'CARD': 'CARD',
            'TRANSFER': 'TRANSFER',
            'CASH': 'CASH',
            'CHEQUE': 'TRANSFER',
        }
        model_method = method_map.get(payment_method.upper(), payment_method)

        try:
            with transaction.atomic():
                SalesInvoicePayments.objects.create(
                    invoice=invoice,
                    amount=amount,
                    payment_method=model_method,
                    reference_number=reference
                )
                invoice.refresh_from_db()

            return Response(SalesInvoiceSerializer(invoice).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            error_msg = e.messages if hasattr(e, 'messages') else (e.message_dict if hasattr(e, 'message_dict') else str(e))
            return Response({'error': error_msg}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['get'], url_path='pdf')
    def pdf(self, request, pk=None):
        """
        Generates and returns the commercial invoice PDF document.
        """
        invoice = self.get_object()
        pdf_buffer = generate_invoice_pdf(invoice)
        response = HttpResponse(pdf_buffer.getvalue(), content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="Invoice_{invoice.invoice_number}.pdf"'
        return response


class CreditNoteViewSet(viewsets.ReadOnlyModelViewSet):
    """
    DRF ViewSet for Credit Notes / Adjustment Memos.
    """
    serializer_class = CreditNoteSerializer
    permission_classes = [IsAuthenticated, IsSalesOrBillingStaff]

    def get_queryset(self):
        queryset = CreditNote.objects.select_related(
            'customer', 'invoice'
        ).prefetch_related('lines__product').order_by('-credit_note_id')
        status_param = self.request.query_params.get('status')
        if status_param:
            queryset = queryset.filter(status=status_param)
        customer_param = self.request.query_params.get('customer')
        if customer_param:
            queryset = queryset.filter(customer_id=customer_param)
        invoice_param = self.request.query_params.get('invoice')
        if invoice_param:
            queryset = queryset.filter(invoice_id=invoice_param)
        return queryset

    @action(detail=True, methods=['get'], url_path='pdf')
    def pdf(self, request, pk=None):
        """
        Generates and returns the credit note PDF document.
        """
        credit_note = self.get_object()
        pdf_buffer = generate_credit_note_pdf(credit_note)
        response = HttpResponse(pdf_buffer.getvalue(), content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="CreditNote_{credit_note.credit_note_number}.pdf"'
        return response


class CustomerViewSet(viewsets.ModelViewSet):
    """
    DRF ViewSet for Customer entities in the Sales & Billing subsystem.
    Provides customer CRUD alongside FIFO bulk payment allocation preview and settlement.
    """
    queryset = Customer.objects.all().order_by('customer_id')
    serializer_class = CustomerSerializer
    permission_classes = [IsAuthenticated, IsSalesOrBillingStaff]

    @action(detail=True, methods=['post'], url_path='preview-payment-allocation')
    def preview_payment_allocation(self, request, pk=None):
        """
        Action A: Dry-run simulation of FIFO bulk payment distribution across open customer invoices.
        Performs zero database mutations and returns projected allocations and statuses.
        """
        customer = self.get_object()
        serializer = BulkPaymentAllocationPayloadSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        from .services import preview_customer_bulk_allocation
        response_data = preview_customer_bulk_allocation(
            customer=customer,
            total_received=serializer.validated_data['amount']
        )
        return Response(BulkPaymentAllocationResponseSerializer(response_data).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='allocate-payment')
    def allocate_payment(self, request, pk=None):
        """
        Action B: Atomic execution of FIFO bulk payment distribution across open customer invoices.
        Records SalesInvoicePayments, auto-updates invoice payment status, and posts GL revenue entries.
        """
        customer = self.get_object()
        serializer = BulkPaymentAllocationPayloadSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        from .services import execute_customer_bulk_allocation
        try:
            response_data = execute_customer_bulk_allocation(
                customer=customer,
                total_received=serializer.validated_data['amount'],
                payment_method=serializer.validated_data.get('payment_method', 'BANK_TRANSFER'),
                reference=serializer.validated_data.get('reference', ''),
                payment_date=serializer.validated_data.get('payment_date')
            )
            # Map final_status to projected_status for serializer schema compatibility
            for alloc in response_data.get('allocations', []):
                if 'final_status' in alloc and 'projected_status' not in alloc:
                    alloc['projected_status'] = alloc['final_status']
            return Response(BulkPaymentAllocationResponseSerializer(response_data).data, status=status.HTTP_200_OK)
        except ValidationError as e:
            error_msg = e.messages if hasattr(e, 'messages') else (e.message_dict if hasattr(e, 'message_dict') else str(e))
            return Response({'error': error_msg}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)








# =============================================================================
# GATE 4 VERTICAL SLICE VIEWS (Slices A, B, C)
# =============================================================================

from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.urls import reverse_lazy
from django.views.generic import ListView, FormView


class InventoryListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """Slice A: Paginated, filtered warehouse inventory list."""
    permission_required = 'core.view_inventory'
    raise_exception = True
    model = Inventory
    template_name = 'core/inventory_list.html'
    paginate_by = 50

    def get_queryset(self):
        qs = Inventory.objects.select_related('product').order_by('product__sku', 'location')
        q = (self.request.GET.get('q') or '').strip()
        location = (self.request.GET.get('location') or '').strip()
        product_type = (self.request.GET.get('product_type') or '').strip()
        if q:
            qs = qs.filter(Q(product__name__icontains=q) | Q(product__sku__icontains=q))
        if location:
            qs = qs.filter(location__icontains=location)
        if product_type:
            qs = qs.filter(product__product_type=product_type)
        return qs


class StockAdjustmentCreateView(LoginRequiredMixin, PermissionRequiredMixin, FormView):
    """Slice A: Submit a pending stock adjustment (approved separately by Plant Manager)."""
    permission_required = 'core.view_inventory'
    raise_exception = True
    template_name = 'core/stock_adjustment_form.html'
    success_url = reverse_lazy('stock_adjustment_create')

    def get_form_class(self):
        from .forms import StockAdjustmentForm
        return StockAdjustmentForm

    def get_context_data(self, **kwargs):
        from .models import StockAdjustment
        ctx = super().get_context_data(**kwargs)
        ctx['pending_adjustments'] = StockAdjustment.objects.select_related(
            'product', 'created_by'
        ).filter(status='PENDING').order_by('-created_at')[:50]
        return ctx

    def form_valid(self, form):
        adj = form.save(commit=False)
        adj.created_by = self.request.user
        adj.status = 'PENDING'
        try:
            adj.save()
        except ValidationError as exc:
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        messages.success(self.request, f"Submitted pending stock adjustment #{adj.adjustment_id}.")
        return super().form_valid(form)


@login_required
@require_POST
@permission_required('core.can_adjust_stock', raise_exception=True)
def stock_adjustment_approve_view(request, adjustment_id):
    """Slice A: Approve a pending stock adjustment under maker-checker dual control."""
    from .models import StockAdjustment
    from core.services import stock

    adj = get_object_or_404(StockAdjustment, pk=adjustment_id)
    try:
        adj.approve(request.user)
        messages.success(request, f"Approved stock adjustment #{adj.adjustment_id}.")
    except (ValidationError, stock.InsufficientStock) as exc:
        messages.error(request, f"Stock adjustment rejected: {exc}")
    except PermissionDenied as exc:
        messages.error(request, str(exc))
        return HttpResponse(str(exc), status=403)
    return redirect('stock_adjustment_create')


@login_required
@permission_required('core.add_billofmaterial', raise_exception=True)
def bom_builder_view(request):
    """Slice A: BOM Builder form enforcing ARCH-02 DAG cycle detection."""
    from .forms import BillOfMaterialForm, BOMItemFormSet

    if request.method == 'POST':
        form = BillOfMaterialForm(request.POST)
        formset = BOMItemFormSet(request.POST, instance=form.instance)
        if form.is_valid():
            formset = BOMItemFormSet(request.POST, instance=form.instance)
            if formset.is_valid():
                try:
                    with transaction.atomic():
                        bom = form.save()
                        formset.instance = bom
                        formset.save()
                    messages.success(request, f"Saved BOM '{bom.name or bom.pk}'.")
                    return redirect('bom_builder')
                except ValidationError as exc:
                    form.add_error(None, str(exc))
    else:
        form = BillOfMaterialForm()
        formset = BOMItemFormSet(instance=BillOfMaterial())

    return render(request, 'core/bom_builder.html', {'form': form, 'formset': formset})


class PurchaseOrderListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """Slice B: Paginated purchase order list."""
    permission_required = 'core.view_procurementorder'
    raise_exception = True
    model = PurchaseOrder
    template_name = 'core/po_list.html'
    paginate_by = 50
    queryset = PurchaseOrder.objects.select_related('supplier', 'created_by', 'approved_by').order_by('-po_id')


@login_required
@permission_required('core.add_procurementorder', raise_exception=True)
def purchase_order_create_view(request):
    """Slice B: Create a DRAFT Purchase Order attributed to request.user."""
    from .forms import PurchaseOrderForm

    if request.method == 'POST':
        form = PurchaseOrderForm(request.POST)
        if form.is_valid():
            po = form.save(commit=False)
            po.created_by = request.user
            po.status = 'DRAFT'
            po.save()
            messages.success(request, f"Created Purchase Order {po.po_number}.")
            return redirect('po_list')
    else:
        form = PurchaseOrderForm()
    return render(request, 'core/po_form.html', {'form': form})


@login_required
@require_POST
@permission_required('core.change_procurementorder', raise_exception=True)
def purchase_order_approve_view(request, po_id):
    """Slice B: Approve a DRAFT Purchase Order enforcing maker-checker separation."""
    po = get_object_or_404(PurchaseOrder, pk=po_id)
    try:
        po.approve(request.user)
        messages.success(request, f"Approved Purchase Order {po.po_number}.")
    except ValidationError as exc:
        messages.error(request, f"Purchase Order approval rejected: {exc}")
    return redirect('po_list')


@login_required
@permission_required('core.change_procurementorder', raise_exception=True)
def grn_receipt_view(request):
    """
    Slice B: Goods Receipt Note workflow.
    - Receives accepted qty into target location via stock.receive() (updates AVCO, triggers post-commit resume).
    - Routes rejected qty into 'RTV-QUARANTINE' (never into Main Warehouse).
    - Enforces core.can_approve_over_delivery when accepted qty exceeds remaining PO balance.
    """
    from .forms import GRNReceiptForm
    from core.services import stock

    if request.method == 'POST':
        form = GRNReceiptForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            po = data.get('purchase_order')
            prod = data['product']
            accepted = data['accepted_quantity'] or Decimal('0.0000')
            rejected = data.get('rejected_quantity') or Decimal('0.0000')
            unit_cost = data['price_per_unit']
            location = (data['location'] or 'Main Warehouse').strip()

            if po and accepted > Decimal('0.0000'):
                po_item = po.items.filter(product=prod).first()
                if po_item:
                    remaining = max(Decimal('0.0000'), po_item.quantity_ordered - po_item.quantity_received)
                    if accepted > remaining:
                        if not request.user.has_perm('core.can_approve_over_delivery'):
                            return HttpResponse("Over-delivery approval requires 'core.can_approve_over_delivery'.", status=403)
                        if not data.get('approve_over_delivery'):
                            form.add_error('accepted_quantity', f"Accepted quantity ({accepted}) exceeds remaining PO balance ({remaining}). Confirm over-delivery approval.")
                            return render(request, 'core/grn_form.html', {'form': form})

            with transaction.atomic():
                if accepted > Decimal('0.0000'):
                    stock.receive(
                        prod,
                        location,
                        accepted,
                        unit_cost,
                        reference=f"GRN-{po.po_number if po else 'DIRECT'}",
                        movement='RECEIPT',
                        notes=f"GRN accepted receipt by {request.user.username}",
                        trigger_resume=True,
                    )
                if rejected > Decimal('0.0000'):
                    stock.receive(
                        prod,
                        'RTV-QUARANTINE',
                        rejected,
                        unit_cost,
                        reference=f"RTV-{po.po_number if po else 'DIRECT'}",
                        movement='RECEIPT',
                        notes=f"GRN rejected stock quarantined by {request.user.username}",
                        trigger_resume=False,
                    )
                if po and accepted > Decimal('0.0000'):
                    po_item = po.items.filter(product=prod).first()
                    if po_item:
                        new_received = min(po_item.quantity_ordered, po_item.quantity_received + accepted)
                        po_item.quantity_received = new_received
                        po_item.save()
            messages.success(request, f"GRN recorded: {accepted} accepted to {location}, {rejected} quarantined to RTV-QUARANTINE.")
            return redirect('po_list')
    else:
        form = GRNReceiptForm()

    return render(request, 'core/grn_form.html', {'form': form})


class ShopFloorWorkOrderListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """Slice C: Paginated shop-floor production list."""
    permission_required = 'core.view_workorder'
    raise_exception = True
    model = WorkOrder
    template_name = 'core/shopfloor_list.html'
    paginate_by = 50
    queryset = WorkOrder.objects.select_related('product').order_by('-work_order_id')


@login_required
@require_POST
@permission_required('core.can_start_production', raise_exception=True)
def shopfloor_start_view(request, wo_id):
    """Slice C: Start production (allocates stock or places on shortage hold)."""
    wo = get_object_or_404(WorkOrder, pk=wo_id)
    try:
        ok, msg = wo.start_production()
        messages.success(request, msg) if ok else messages.warning(request, msg)
    except ValidationError as exc:
        messages.error(request, str(exc))
    return redirect('shopfloor_list')


@login_required
@require_POST
@permission_required('core.change_workorderinstruction', raise_exception=True)
def shopfloor_consume_view(request, wo_id):
    """Slice C: Log incremental raw-material consumption on an active Work Order."""
    from .forms import ShopFloorConsumptionForm
    from core.services import stock

    wo = get_object_or_404(WorkOrder, pk=wo_id)
    if wo.status != 'IN_PROGRESS':
        messages.error(request, f"Work Order {wo.work_order_code} is not IN_PROGRESS.")
        return redirect('shopfloor_list')

    form = ShopFloorConsumptionForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Invalid consumption payload.")
        return redirect('shopfloor_list')

    line = wo.material_lines.filter(component_id=form.cleaned_data['component_id']).first()
    if not line:
        messages.error(request, "Component not found on Work Order.")
        return redirect('shopfloor_list')

    qty = form.cleaned_data['quantity']
    try:
        with transaction.atomic():
            stock.consume_reserved(
                line.component,
                wo.source_location or 'Main Warehouse',
                qty,
                reference=wo.work_order_code or f'WO-{wo.pk}',
                work_order=wo,
                notes=f"Shop-floor form consumption by {request.user.username}",
            )
            line.quantity_actual = (line.quantity_actual or Decimal('0.0000')) + qty
            line.deducted_quantity = (line.deducted_quantity or Decimal('0.0000')) + qty
            line.save(update_fields=['quantity_actual', 'deducted_quantity'])
        messages.success(request, f"Logged consumption of {qty} {line.component.name}.")
    except stock.InsufficientStock as exc:
        messages.error(request, str(exc))
    return redirect('shopfloor_list')


@login_required
@require_POST
@permission_required('core.can_start_production', raise_exception=True)
def shopfloor_complete_view(request, wo_id):
    """Slice C: Complete active Work Order and trigger Phase 3 reconciliation."""
    from .forms import ShopFloorCompleteForm

    wo = get_object_or_404(WorkOrder, pk=wo_id)
    form = ShopFloorCompleteForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Invalid completion quantity.")
        return redirect('shopfloor_list')

    try:
        with transaction.atomic():
            wo.instructions.filter(status='IN_PROGRESS').update(status='COMPLETED')
            wo.actual_quantity_produced = form.cleaned_data['actual_quantity_produced']
            wo.scrap_quantity = form.cleaned_data.get('scrap_quantity') or Decimal('0.0000')
            wo.scrap_reason = form.cleaned_data.get('scrap_reason') or ''
            wo.status = 'COMPLETED'
            wo.production_end_date = wo.production_end_date or timezone.now()
            wo.save(update_fields=['status', 'production_end_date', 'actual_quantity_produced', 'scrap_quantity', 'scrap_reason'])
            wo.process_inventory()
        messages.success(request, f"Completed Work Order {wo.work_order_code}.")
    except ValidationError as exc:
        messages.error(request, str(exc))
    return redirect('shopfloor_list')


@login_required
@require_POST
@permission_required('core.can_start_production', raise_exception=True)
def shopfloor_cancel_view(request, wo_id):
    """Slice C: Cancel an active Work Order and release remaining allocated stock."""
    from core.services import stock

    wo = get_object_or_404(WorkOrder, pk=wo_id)
    if wo.status == 'COMPLETED':
        messages.error(request, "Cannot cancel a COMPLETED Work Order.")
        return redirect('shopfloor_list')

    with transaction.atomic():
        location = wo.source_location or 'Main Warehouse'
        for line in wo.material_lines.select_related('component'):
            reserved_remaining = (line.quantity_expected or Decimal('0.0000')) - (line.deducted_quantity or Decimal('0.0000'))
            if reserved_remaining > Decimal('0.0000') and wo.is_inventory_allocated:
                stock.release(
                    line.component,
                    location,
                    reserved_remaining,
                    reference=wo.work_order_code or f'WO-{wo.pk}',
                )
        wo.status = 'CANCELLED'
        wo.is_inventory_allocated = False
        wo.save(update_fields=['status', 'is_inventory_allocated'])
    messages.info(request, f"Cancelled Work Order {wo.work_order_code} and released allocations.")
    return redirect('shopfloor_list')


# =============================================================================
# GATE 4 SLICES D & E VIEWS (Sales, Dispatch, Invoicing, Returns & Ledger Reports)
# =============================================================================

class SalesOrderListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """Slice D: Paginated Sales Order list."""
    permission_required = 'core.view_salesorder'
    raise_exception = True
    model = SalesOrder
    template_name = 'core/sales_order_list.html'
    paginate_by = 50
    queryset = SalesOrder.objects.select_related('customer').order_by('-id')


@login_required
@permission_required('core.add_salesorder', raise_exception=True)
def sales_order_create_view(request):
    """Slice D: Create SalesOrder with inline items enforcing positive quantities (FIN-06)."""
    from .forms import SalesOrderCreateForm, SalesOrderItemFormSet

    if request.method == 'POST':
        form = SalesOrderCreateForm(request.POST)
        formset = SalesOrderItemFormSet(request.POST, instance=form.instance)
        if form.is_valid() and formset.is_valid():
            try:
                with transaction.atomic():
                    so = form.save()
                    formset.instance = so
                    formset.save()
                messages.success(request, f"Created Sales Order {so.order_number}.")
                return redirect('sales_order_list')
            except ValidationError as exc:
                form.add_error(None, str(exc))
    else:
        form = SalesOrderCreateForm()
        formset = SalesOrderItemFormSet(instance=SalesOrder())
    return render(request, 'core/sales_order_form.html', {'form': form, 'formset': formset})


@login_required
@require_POST
@permission_required('core.change_salesorder', raise_exception=True)
def sales_order_confirm_view(request, so_id):
    """Slice D: Confirm SalesOrder and generate posted invoice when ORDER_BASED."""
    so = get_object_or_404(SalesOrder, pk=so_id)
    try:
        inv = so.confirm_and_generate_invoice()
        messages.success(request, f"Confirmed {so.order_number}" + (f" -> Invoice {inv.invoice_number}." if inv else "."))
    except ValidationError as exc:
        messages.error(request, str(exc))
    return redirect('sales_order_list')


@login_required
@permission_required('core.add_dispatchrecord', raise_exception=True)
def dispatch_create_view(request):
    """Slice D: Create outbound DispatchRecord routing stock deduction via stock.dispatch()."""
    from .forms import DispatchCreateForm

    if request.method == 'POST':
        form = DispatchCreateForm(request.POST)
        if form.is_valid():
            try:
                disp = form.save()
                messages.success(request, f"Recorded Dispatch {disp.dispatch_code}.")
                return redirect('sales_order_list')
            except ValidationError as exc:
                form.add_error(None, str(exc))
    else:
        form = DispatchCreateForm()
    return render(request, 'core/dispatch_form.html', {'form': form})


class SalesInvoiceListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """Slice D: Paginated Sales Invoice list."""
    permission_required = 'core.view_salesinvoice'
    raise_exception = True
    model = SalesInvoice
    template_name = 'core/sales_invoice_list.html'
    paginate_by = 50
    queryset = SalesInvoice.objects.select_related('customer', 'sales_order').order_by('-invoice_id')


@login_required
@permission_required('core.view_salesinvoice', raise_exception=True)
def sales_invoice_detail_view(request, invoice_id):
    """Slice D: Commercial invoice detail with KRA eTIMS readiness summary, payment, and CN forms."""
    from .forms import InvoiceDraftUpdateForm, InvoicePaymentForm, CreditNoteIssueForm

    invoice = get_object_or_404(
        SalesInvoice.objects.select_related('customer', 'sales_order').prefetch_related('lines__product'),
        pk=invoice_id,
    )
    return render(request, 'core/sales_invoice_detail.html', {
        'invoice': invoice,
        'edit_form': InvoiceDraftUpdateForm(instance=invoice),
        'payment_form': InvoicePaymentForm(),
        'credit_note_form': CreditNoteIssueForm(),
    })


@login_required
@require_POST
@permission_required('core.change_salesinvoice', raise_exception=True)
def sales_invoice_edit_view(request, invoice_id):
    """Slice D: Update a DRAFT invoice; rejects edits on POSTED/finalized invoices (FIN-07)."""
    from .forms import InvoiceDraftUpdateForm

    invoice = get_object_or_404(SalesInvoice, pk=invoice_id)
    if invoice.status != 'DRAFT':
        return HttpResponse("Posted invoices are immutable (FIN-07). Issue a Credit Note instead.", status=400)

    form = InvoiceDraftUpdateForm(request.POST, instance=invoice)
    if form.is_valid():
        inv = form.save(commit=False)
        inv.total_amount = (Decimal(str(inv.subtotal or '0.00')) + Decimal(str(inv.tax_amount or '0.00'))).quantize(Decimal('0.01'))
        try:
            inv.save()
            messages.success(request, f"Updated draft invoice {inv.invoice_number}.")
        except ValidationError as exc:
            return HttpResponse(str(exc), status=400)
    return redirect('sales_invoice_detail', invoice_id=invoice.pk)


@login_required
@require_POST
@permission_required('core.change_salesinvoice', raise_exception=True)
def sales_invoice_post_view(request, invoice_id):
    """Slice D: Transition DRAFT invoice to POSTED (becomes immutable and posts single REVENUE/SALES)."""
    invoice = get_object_or_404(SalesInvoice, pk=invoice_id)
    try:
        invoice.transition('POSTED', save=True)
        messages.success(request, f"Posted invoice {invoice.invoice_number}.")
    except ValidationError as exc:
        return HttpResponse(str(exc), status=400)
    return redirect('sales_invoice_detail', invoice_id=invoice.pk)


@login_required
@require_POST
@permission_required('core.add_salesinvoicepayments', raise_exception=True)
def sales_invoice_pay_view(request, invoice_id):
    """Slice D: Record customer payment (posts RECEIPT/ACCOUNTS_RECEIVABLE, never alters P&L REVENUE)."""
    from .forms import InvoicePaymentForm

    invoice = get_object_or_404(SalesInvoice, pk=invoice_id)
    form = InvoicePaymentForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid payment payload.", status=400)
    try:
        payment = form.save(commit=False)
        payment.invoice = invoice
        payment.save()
        messages.success(request, f"Recorded payment of {payment.amount} against {invoice.invoice_number}.")
    except ValidationError as exc:
        return HttpResponse(str(exc), status=400)
    return redirect('sales_invoice_detail', invoice_id=invoice.pk)


@login_required
@require_POST
@permission_required('core.add_creditnote', raise_exception=True)
def sales_invoice_credit_note_view(request, invoice_id):
    """Slice D: Issue a posted Credit Note against a posted Sales Invoice."""
    from .forms import CreditNoteIssueForm

    invoice = get_object_or_404(SalesInvoice, pk=invoice_id)
    form = CreditNoteIssueForm(request.POST)
    if not form.is_valid():
        return HttpResponse("Invalid credit note payload.", status=400)
    data = form.cleaned_data
    with transaction.atomic():
        cn = CreditNote.objects.create(
            invoice=invoice,
            customer=invoice.customer,
            issue_date=timezone.now().date(),
            status='DRAFT',
            reason=data['reason'],
        )
        CreditNoteLine.objects.create(
            credit_note=cn,
            product=data['product'],
            quantity=data['quantity'],
            unit_price=data['unit_price'],
            tax_rate=data.get('tax_rate') or Decimal('0.00'),
        )
        cn.refresh_from_db()
        cn.status = 'POSTED'
        cn.save()
    messages.success(request, f"Issued Credit Note {cn.credit_note_number}.")
    return redirect('sales_invoice_detail', invoice_id=invoice.pk)


@login_required
@permission_required('core.add_return', raise_exception=True)
def return_create_view(request):
    """Slice D: Customer RMA return form enforcing cumulative dispatch ceiling (FIN-08)."""
    from .forms import ReturnCreateForm

    if request.method == 'POST':
        form = ReturnCreateForm(request.POST)
        if form.is_valid():
            try:
                ret = form.save()
                messages.success(request, f"Recorded Return #{ret.return_id}.")
                return redirect('sales_order_list')
            except ValidationError as exc:
                form.add_error(None, str(exc))
    else:
        form = ReturnCreateForm()
    return render(request, 'core/return_form.html', {'form': form})


@login_required
@permission_required('core.view_financial_reports', raise_exception=True)
def ledger_reports_view(request):
    """
    Slice E (G4-06): Ledger-derived Financial Reports strictly gated on core.view_financial_reports.
    - P&L derived strictly from FinanceEntry(entry_type='REVENUE') vs FinanceEntry(entry_type='EXPENSE'),
      excluding entry_type='RECEIPT'.
    - Date-bounded (defaults to last 90 days when no dates are supplied) and paginated at 50 rows/page.
    """
    from datetime import datetime, timedelta
    from django.core.paginator import Paginator
    from django.db.models import Sum
    from .reports import get_cogm_report, get_ar_ap_aging_report

    today = timezone.now().date()
    default_start = today - timedelta(days=90)

    start_str = (request.GET.get('start_date') or '').strip()
    end_str = (request.GET.get('end_date') or '').strip()

    try:
        start_date = datetime.strptime(start_str, '%Y-%m-%d').date() if start_str else default_start
    except ValueError:
        start_date = default_start
    try:
        end_date = datetime.strptime(end_str, '%Y-%m-%d').date() if end_str else today
    except ValueError:
        end_date = today

    fin_qs = FinanceEntry.objects.filter(entry_date__gte=start_date, entry_date__lte=end_date).order_by('-entry_date', '-finance_entry_id')

    ledger_revenue = fin_qs.filter(entry_type='REVENUE').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')
    ledger_expenses = fin_qs.filter(entry_type='EXPENSE').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')
    receipts_memo = fin_qs.filter(entry_type='RECEIPT').aggregate(t=Sum('amount'))['t'] or Decimal('0.00')

    disp_qs = DispatchRecord.objects.filter(
        status='DELIVERED',
        dispatch_date__gte=start_date,
        dispatch_date__lte=end_date,
    ).select_related('product')
    cogs = Decimal('0.00')
    for disp in disp_qs:
        loc = disp.source_location or 'Main Warehouse'
        inv = Inventory.objects.filter(product=disp.product, location=loc).first()
        unit_cost = inv.unit_cost if (inv and inv.unit_cost) else Decimal('0.0000')
        cogs += (disp.quantity_dispatched or Decimal('0.0000')) * unit_cost
    cogs = cogs.quantize(Decimal('0.01'))

    gross_profit = (ledger_revenue - cogs).quantize(Decimal('0.01'))
    net_income = (gross_profit - ledger_expenses).quantize(Decimal('0.01'))

    cogm = get_cogm_report(start_date, end_date)
    aging_raw = get_ar_ap_aging_report()
    # Strictly exclude unposted DRAFT/CANCELLED invoices in ledger-derived AR aging
    posted_ar_invoices = SalesInvoice.objects.filter(status__in=['POSTED', 'PARTIALLY_PAID']).select_related('customer')
    ar_aging = {
        'current_30': Decimal('0.00'),
        'days_31_60': Decimal('0.00'),
        'days_61_90': Decimal('0.00'),
        'days_90_plus': Decimal('0.00'),
        'total_ar': Decimal('0.00'),
    }
    for inv in posted_ar_invoices:
        bal = inv.remaining_balance
        if bal <= Decimal('0.00'):
            continue
        ar_aging['total_ar'] += bal
        days_overdue = (today - inv.invoice_date).days if inv.invoice_date else 0
        if days_overdue <= 30:
            ar_aging['current_30'] += bal
        elif days_overdue <= 60:
            ar_aging['days_31_60'] += bal
        elif days_overdue <= 90:
            ar_aging['days_61_90'] += bal
        else:
            ar_aging['days_90_plus'] += bal

    paginator = Paginator(fin_qs, 50)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'core/ledger_reports.html', {
        'start_date': start_date.strftime('%Y-%m-%d'),
        'end_date': end_date.strftime('%Y-%m-%d'),
        'ledger_pnl': {
            'revenue': ledger_revenue,
            'cogs': cogs,
            'gross_profit': gross_profit,
            'expenses': ledger_expenses,
            'net_income': net_income,
            'receipts_memo': receipts_memo,
        },
        'cogm': cogm,
        'ar_aging': ar_aging,
        'ap_aging': aging_raw['ap_aging'],
        'page_obj': page_obj,
    })






