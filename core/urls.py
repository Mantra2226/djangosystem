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

    # Backward-compatible URL aliases
    path('home/', views.home, name='home_alias'),
    path('home.html', views.index, name='home.html'),
    path('base/', views.index, name='base'),

    # DRF Shop-Floor & Sales/Billing ViewSets
    path('api/', include(router.urls)),
]
