import logging
from datetime import timedelta
from django.contrib.admin.models import LogEntry
from django.contrib.sessions.models import Session
from django.core.management.base import BaseCommand
from django.utils import timezone

logger = logging.getLogger(__name__)

# Immutable ledger & operational audit tables that must NEVER be touched by log purges (DR-12 / G4-08)
PROTECTED_LEDGER_MODELS = ('StockTransaction', 'FinanceEntry', 'ProcessExecutionLog')


class Command(BaseCommand):
    help = (
        'Purge expired sessions and old non-ledger admin diagnostic entries while '
        'strictly preserving StockTransaction, FinanceEntry, and ProcessExecutionLog.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--days',
            type=int,
            default=30,
            help='Retention window in days for non-ledger diagnostic records (default: 30).',
        )

    def handle(self, *args, **options):
        days = max(1, int(options['days']))
        now = timezone.now()
        cutoff = now - timedelta(days=days)

        expired_sessions, _ = Session.objects.filter(expire_date__lt=now).delete()
        old_admin_logs, _ = LogEntry.objects.filter(action_time__lt=cutoff).delete()

        msg = (
            f"purge_diagnostic_logs complete (cutoff={days}d): deleted {expired_sessions} expired session(s) "
            f"and {old_admin_logs} old admin log entry(ies). Protected ledgers untouched: "
            f"{', '.join(PROTECTED_LEDGER_MODELS)}."
        )
        logger.info(msg)
        self.stdout.write(msg)
