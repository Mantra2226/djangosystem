import logging
from django.core.management.base import BaseCommand
from core.services import stock

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Evaluate held ProductionOrders and auto-resume orders whose stock is now sufficient.'

    def handle(self, *args, **options):
        resumed = stock.resume_held_orders()
        count = len(resumed)
        msg = f'resume_held_orders complete: resumed {count} held order(s).'
        logger.info(msg)
        self.stdout.write(msg)
