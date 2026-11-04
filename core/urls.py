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
    path('supplier_form/', views.supplier_form, name='supplier_form'),
    path('customer_form/', views.customer_form, name='customer_form'),  
    path('dispatch_form/', views.dispatch_form, name='dispatch_form'),
    path('finance_entry_form/', views.finance_entry_form, name='finance_entry_form'),
    path('loss_record_form/', views.loss_record_form, name='loss_record_form'),
    path('procurement_form/', views.procurement_form, name='procurement_form'),
    path('product_form/', views.product_form, name='product_form'),
    path('return_form/', views.return_form, name='return_form'),
    path('mrp_resolve_action/', views.mrp_resolve_action, name='mrp_resolve_action'),
    path('reports/', views.reports_dashboard_view, name='reports_dashboard'),
    path('admin/reports-dashboard/', views.reports_dashboard_view, name='admin_reports_dashboard'),
    path('analytics/export/financial/', views.export_financial_analytics_excel, name='export_financial_analytics_excel'),
    path('analytics/export/shopfloor/', views.export_shopfloor_analytics_excel, name='export_shopfloor_analytics_excel'),

    # Backward-compatible URL aliases
    path('home/', views.home, name='home_alias'),
    path('home.html', views.index, name='home.html'),
    path('base/', views.index, name='base'),
    path('raw_material_form/', views.product_form, name='raw_material_form'),
    path('financial_entry_form/', views.finance_entry_form, name='financial_entry_form'),

    # RESTful JSON API Endpoints
    path('api/products/', views.api_products_list_create, name='api_products_list_create'),
    path('api/work-orders/', views.api_work_orders_list, name='api_work_orders_list'),
    path('api/inventory/', views.api_inventory_list, name='api_inventory_list'),
    path('api/production-orders/', views.api_production_orders_list, name='api_production_orders_list'),
    path('api/sales-orders/', views.api_sales_orders_list, name='api_sales_orders_list'),
    path('api/procurements/', views.api_procurement_orders_list, name='api_procurement_orders_list'),

    # DRF Shop-Floor & Sales/Billing ViewSets
    path('api/', include(router.urls)),
]
