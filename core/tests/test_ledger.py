"""General ledger and billing invariant tests (Gate 1, Step 1.4)."""

from decimal import Decimal
from django.db.models import Sum
from django.test import TestCase

from core.models import CreditNote, FinanceEntry, SalesInvoicePayments
from core.services.billing_services import execute_customer_bulk_allocation
from core.tests.factories import CustomerFactory, SalesInvoiceFactory


class FIN01LedgerDoubleRevenueTest(TestCase):
    """FIN-01: Payment of a posted invoice must record a RECEIPT, never a second REVENUE entry."""

    def test_payment_does_not_double_count_revenue(self):
        invoice = SalesInvoiceFactory(
            status='POSTED',
            subtotal=Decimal('1000.00'),
            tax_amount=Decimal('0.00'),
        )
        SalesInvoicePayments.objects.create(
            invoice=invoice,
            amount=Decimal('1000.00'),
            payment_method='CASH',
            reference_number='PAY-001',
        )

        revenue_total = (
            FinanceEntry.objects.filter(entry_type='REVENUE', category='SALES')
            .aggregate(total=Sum('amount'))['total']
            or Decimal('0.00')
        )
        receipt_entries = FinanceEntry.objects.filter(entry_type='RECEIPT')
        receipt_total = receipt_entries.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

        self.assertEqual(revenue_total, Decimal('1000.00'))
        self.assertEqual(receipt_entries.count(), 1)
        self.assertEqual(receipt_total, Decimal('1000.00'))


class FIN03CurrencyOverflowTest(TestCase):
    """FIN-03: Confirming a KES 150,000,000.00 invoice must create its ledger entry without DataError."""

    def test_large_invoice_posts_ledger_without_overflow(self):
        invoice = SalesInvoiceFactory(
            status='POSTED',
            subtotal=Decimal('150000000.00'),
            tax_amount=Decimal('0.00'),
        )
        self.assertTrue(
            FinanceEntry.objects.filter(
                sales_invoice=invoice,
                entry_type='REVENUE',
                amount=Decimal('150000000.00'),
            ).exists()
        )


class FIN04CreditNoteLedgerTest(TestCase):
    """FIN-04: Surplus payments and multiple credit notes on one invoice must post distinct ledger rows."""

    def test_surplus_payment_without_open_invoice_creates_customer_credit_liability(self):
        customer = CustomerFactory()
        execute_customer_bulk_allocation(
            customer,
            Decimal('500.00'),
            payment_method='CASH',
            reference='SURPLUS-01',
        )

        self.assertTrue(
            FinanceEntry.objects.filter(
                category='CUSTOMER_CREDIT_LIABILITY',
                amount=Decimal('500.00'),
            ).exists()
        )

    def test_two_credit_notes_on_same_invoice_create_two_distinct_ledger_entries(self):
        invoice = SalesInvoiceFactory(
            status='POSTED',
            subtotal=Decimal('1000.00'),
            tax_amount=Decimal('0.00'),
        )
        CreditNote.objects.create(
            invoice=invoice,
            customer=invoice.customer,
            status='POSTED',
            subtotal=Decimal('100.00'),
            total_amount=Decimal('100.00'),
            reason='Adjustment 1',
        )
        CreditNote.objects.create(
            invoice=invoice,
            customer=invoice.customer,
            status='POSTED',
            subtotal=Decimal('200.00'),
            total_amount=Decimal('200.00'),
            reason='Adjustment 2',
        )

        self.assertEqual(
            FinanceEntry.objects.filter(
                sales_invoice=invoice,
                category='CUSTOMER_REFUND',
            ).count(),
            2,
        )
