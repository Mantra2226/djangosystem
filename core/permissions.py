"""
DRF PERMISSION CLASSES (core/permissions.py)

Role-Based Authorization & Object-Level Lifecycle Guards for Shop-Floor MES/ERP
and Sales/Billing Subsystems. Enforces explicit Django Group and Permission checks
without generic is_staff bypasses (LR-09, SEC-07, SEC-08, SEC-09).
"""

from rest_framework.permissions import BasePermission, SAFE_METHODS


class IsProductionSupervisor(BasePermission):
    """
    Grants access if the user is a superuser, belongs to 'Production Supervisor',
    or holds 'core.can_start_production' / 'core.can_resolve_shortage'.
    """

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if not (user and user.is_authenticated):
            return False
        if user.is_superuser:
            return True
        action = getattr(view, 'action', None)
        if action in ('start_production', 'complete_order'):
            return (
                user.has_perm('core.can_start_production')
                or user.groups.filter(name='Production Supervisor').exists()
            )
        if action == 'resolve_shortage':
            return (
                user.has_perm('core.can_resolve_shortage')
                or user.groups.filter(name__in=['Production Supervisor', 'Plant Manager']).exists()
            )
        return (
            user.groups.filter(name='Production Supervisor').exists()
            or user.has_perm('core.can_start_production')
            or user.has_perm('core.can_resolve_shortage')
        )


class IsShopFloorOperatorOrSupervisor(BasePermission):
    """
    Grants access if the user is a superuser, belongs to 'Shop Floor Operator',
    'Production Supervisor', or 'Plant Manager', or holds 'core.view_workorder'.
    """

    ALLOWED_GROUPS = ('Shop Floor Operator', 'Production Supervisor', 'Plant Manager')

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if not (user and user.is_authenticated):
            return False
        if user.is_superuser:
            return True
        action = getattr(view, 'action', None)
        if action == 'log_material':
            return (
                user.groups.filter(name__in=['Shop Floor Operator', 'Production Supervisor']).exists()
                or user.has_perm('core.change_workorderinstruction')
                or user.has_perm('core.change_workorder')
            )
        return (
            user.groups.filter(name__in=self.ALLOWED_GROUPS).exists()
            or user.has_perm('core.view_workorder')
        )


class IsWorkOrderActiveForLogging(BasePermission):
    """
    Object-level permission enforcing that material consumption can ONLY be
    logged on Work Orders currently in 'IN_PROGRESS' status.
    """

    message = "Material consumption can only be logged on active 'IN_PROGRESS' Work Orders."

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)

    def has_object_permission(self, request, view, obj):
        return getattr(obj, 'status', None) == 'IN_PROGRESS'


class IsSalesOrBillingStaff(BasePermission):
    """
    Grants access to Sales and Billing subsystem endpoints strictly via canonical
    Group memberships or model permissions (never generic staff flags).
    """

    SALES_AND_BILLING_GROUPS = {'Sales Representative', 'Billing Officer'}
    PAYMENT_ACTIONS = {'record_payment', 'allocate_payment', 'preview_payment_allocation'}

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if not (user and user.is_authenticated):
            return False
        if user.is_superuser:
            return True

        action = getattr(view, 'action', None)
        user_groups = set(user.groups.values_list('name', flat=True))

        if action in self.PAYMENT_ACTIONS:
            return (
                'Billing Officer' in user_groups
                or user.has_perm('core.add_salesinvoicepayments')
            )

        if user_groups & self.SALES_AND_BILLING_GROUPS:
            return True

        if request.method in SAFE_METHODS:
            return any(
                user.has_perm(p)
                for p in (
                    'core.view_salesorder',
                    'core.view_salesinvoice',
                    'core.view_creditnote',
                    'core.view_customer',
                    'core.view_financial_reports',
                )
            )

        return any(
            user.has_perm(p)
            for p in (
                'core.add_salesorder',
                'core.change_salesorder',
                'core.add_salesinvoice',
                'core.change_salesinvoice',
                'core.add_creditnote',
                'core.add_customer',
                'core.change_customer',
            )
        )
