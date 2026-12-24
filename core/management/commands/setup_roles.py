from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand

ROLES = {
    'Shop Floor Operator': [
        'view_workorder',
        'view_productionorder',
        'change_workorderinstruction',
    ],
    'Warehouse Clerk': [
        'view_inventory',
        'view_stocktransaction',
        'add_dispatchrecord',
        'view_dispatchrecord',
        'add_return',
        'view_procurementorder',
        'change_procurementorder',
    ],
    'Procurement Officer': [
        'view_supplier',
        'add_supplier',
        'change_supplier',
        'view_product',
        'view_procurementorder',
        'add_procurementorder',
        'change_procurementorder',
    ],
    'Sales Representative': [
        'view_customer',
        'add_customer',
        'change_customer',
        'view_salesorder',
        'add_salesorder',
        'change_salesorder',
    ],
    'Billing Officer': [
        'view_salesinvoice',
        'add_salesinvoice',
        'change_salesinvoice',
        'view_salesinvoicepayments',
        'add_salesinvoicepayments',
        'view_creditnote',
        'add_creditnote',
        'view_financial_reports',
    ],
    'Production Supervisor': [
        'view_workorder',
        'add_workorder',
        'change_workorder',
        'view_productionorder',
        'add_productionorder',
        'change_productionorder',
        'view_inventory',
        'can_start_production',
        'can_resolve_shortage',
    ],
    'Plant Manager': [
        'view_workorder',
        'view_productionorder',
        'view_inventory',
        'view_financeentry',
        'can_resolve_shortage',
        'can_approve_over_delivery',
        'can_adjust_stock',
        'view_financial_reports',
    ],
}


class Command(BaseCommand):
    help = 'Create or update the 7 canonical ERP role groups and their permissions.'

    def handle(self, *args, **options):
        for name, codenames in ROLES.items():
            group, _ = Group.objects.get_or_create(name=name)
            perms = [
                Permission.objects.get(content_type__app_label='core', codename=codename)
                for codename in codenames
            ]
            group.permissions.set(perms)
            self.stdout.write(f'{name}: {len(perms)} permissions')
