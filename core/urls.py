from django.urls import include, path
from django.contrib.auth import views as auth_views
from django.views.generic import RedirectView
from rest_framework.routers import DefaultRouter
from core import views

router = DefaultRouter()
router.register(r'shopfloor/work-orders', views.WorkOrderViewSet, basename='shopfloor-workorder')
router.register(r'sales/orders', views.SalesOrderViewSet, basename='sales-order')
router.register(r'sales/invoices', views.SalesInvoiceViewSet, basename='sales-invoice')
router.register(r'sales/credit-notes', views.CreditNoteViewSet, basename='credit-note')
router.register(r'sales/customers', views.CustomerViewSet, basename='sales-customer')

urlpatterns = [
    path("", views.home, name="home"),
    path(
        "login/",
        auth_views.LoginView.as_view(template_name="registration/login.html"),
        name="login",
    ),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path('index/', views.index, name='index'),
    path('mrp_resolve_action/', views.mrp_resolve_action, name='mrp_resolve_action'),
    path('reports/', views.reports_dashboard_view, name='reports_dashboard'),
    path('admin/reports-dashboard/', views.reports_dashboard_view, name='admin_reports_dashboard'),
    path('analytics/export/financial/', views.export_financial_analytics_excel, name='export_financial_analytics_excel'),
    path('analytics/export/shopfloor/', views.export_shopfloor_analytics_excel, name='export_shopfloor_analytics_excel'),

    # Gate 4 Slice A: Inventory, Stock Adjustment & BOM Builder
    path('inventory/', views.InventoryListView.as_view(), name='inventory_list'),
    path('inventory/adjust/', views.StockAdjustmentCreateView.as_view(), name='stock_adjustment_create'),
    path('inventory/adjust/<int:adjustment_id>/approve/', views.stock_adjustment_approve_view, name='stock_adjustment_approve'),
    path('bom/builder/', views.bom_builder_view, name='bom_builder'),

    # Gate 4 Slice B: Procurement, PO Approval & GRN
    path('procurement/purchase-orders/', views.PurchaseOrderListView.as_view(), name='po_list'),
    path('procurement/purchase-orders/new/', views.purchase_order_create_view, name='po_create'),
    path('procurement/purchase-orders/<int:po_id>/approve/', views.purchase_order_approve_view, name='po_approve'),
    path('procurement/grn/', views.grn_receipt_view, name='grn_receipt'),

    # Gate 4 Slice C: Shop-Floor Production
    path('production/work-orders/', views.ShopFloorWorkOrderListView.as_view(), name='shopfloor_list'),
    path('production/work-orders/<int:wo_id>/start/', views.shopfloor_start_view, name='shopfloor_start'),
    path('production/work-orders/<int:wo_id>/consume/', views.shopfloor_consume_view, name='shopfloor_consume'),
    path('production/work-orders/<int:wo_id>/complete/', views.shopfloor_complete_view, name='shopfloor_complete'),
    path('production/work-orders/<int:wo_id>/cancel/', views.shopfloor_cancel_view, name='shopfloor_cancel'),

    # Gate 4 Slice D: Sales, Dispatch, Invoicing, Payments, Credit Notes & Returns
    path('sales/orders/', views.SalesOrderListView.as_view(), name='sales_order_list'),
    path('sales/orders/new/', views.sales_order_create_view, name='sales_order_create'),
    path('sales/orders/<int:so_id>/confirm/', views.sales_order_confirm_view, name='sales_order_confirm'),
    path('sales/dispatches/new/', views.dispatch_create_view, name='dispatch_create'),
    path('sales/invoices/', views.SalesInvoiceListView.as_view(), name='sales_invoice_list'),
    path('sales/invoices/<int:invoice_id>/', views.sales_invoice_detail_view, name='sales_invoice_detail'),
    path('sales/invoices/<int:invoice_id>/edit/', views.sales_invoice_edit_view, name='sales_invoice_edit'),
    path('sales/invoices/<int:invoice_id>/post/', views.sales_invoice_post_view, name='sales_invoice_post'),
    path('sales/invoices/<int:invoice_id>/pay/', views.sales_invoice_pay_view, name='sales_invoice_pay'),
    path('sales/invoices/<int:invoice_id>/credit-note/', views.sales_invoice_credit_note_view, name='sales_invoice_credit_note'),
    path('sales/returns/new/', views.return_create_view, name='return_create'),

    # Gate 4 Slice E: Ledger-Derived Financial Reports
    path('reports/ledger/', views.ledger_reports_view, name='ledger_reports'),

    # Backward-compatible URL aliases
    path('home/', views.home, name='home_alias'),
    path('home.html', views.index, name='home.html'),
    path('base/', views.index, name='base'),

    # DRF Shop-Floor & Sales/Billing ViewSets
    path('api/', include(router.urls)),
]
