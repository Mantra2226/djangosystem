import logging
from decimal import Decimal
from django.core.management.base import BaseCommand
from core.models import Inventory

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Scan Inventory rows at or below the low-stock reorder threshold.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--threshold',
            type=str,
            default='10.0000',
            help='Low-stock quantity_available threshold (default: 10.0000).',
        )

    def handle(self, *args, **options):
        threshold = Decimal(str(options['threshold']))
        low_rows = list(
            Inventory.objects.select_related('product')
            .filter(quantity_available__lte=threshold)
            .order_by('location', 'product__sku')
        )
        for inv in low_rows:
            line = (
                f'[LOW STOCK] {inv.product.sku} ({inv.product.name}) at {inv.location}: '
                f'available={inv.quantity_available}, allocated={inv.quantity_allocated}, threshold={threshold}'
            )
            logger.warning(line)
            self.stdout.write(line)

        summary = f'check_low_stock complete: {len(low_rows)} item(s) at or below {threshold}.'
        logger.info(summary)
        self.stdout.write(summary)
