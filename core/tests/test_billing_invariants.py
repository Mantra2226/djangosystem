"""Gate 2 Step 2.4 billing, ledger, precision, and line-item invariant tests."""

from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.test import TestCase
from django.utils import timezone

from core.models import (
    CreditNote,
    CreditNoteLine,
    FinanceEntry,
    PurchaseOrder,
    PurchaseOrderItem,
    SalesInvoice,
    SalesInvoiceLine,
    SalesInvoicePayments,
    SalesOrder,
    SalesOrderItem,
)
from core.reports import get_profit_and_loss_summary
from core.services import stock
from core.tests.factories import (
    CustomerFactory,
    FinishedProductFactory,
    RawProductFactory,
    SalesInvoiceFactory,
    SupplierFactory,
)


class FIN06LineItemIntegrityTest(TestCase):
    """FIN-06 & G2-02: Positive quantity enforcement and PO supplier ownership."""

    def setUp(self):
        self.customer = CustomerFactory()
        self.finished = FinishedProductFactory(selling_price=Decimal('100.00'))
        self.supplier_a = SupplierFactory(name='Supplier Alpha')
        self.supplier_b = SupplierFactory(name='Supplier Beta')
        self.raw_a = RawProductFactory(supplier=self.supplier_a)

    def test_sales_order_item_rejects_zero_and_negative_quantity_on_save(self):
        so = SalesOrder.objects.create(customer=self.customer)
        for bad_qty in (Decimal('0.00'), Decimal('-5.00')):
            with self.assertRaises(ValidationError):
                SalesOrderItem.objects.create(
                    sales_order=so,
                    product=self.finished,
                    quantity_ordered=bad_qty,
                    unit_price=Decimal('100.00'),
                )

    def test_sales_order_item_db_constraint_rejects_non_positive_quantity(self):
        so = SalesOrder.objects.create(customer=self.customer)
        item = SalesOrderItem.objects.create(
            sales_order=so,
            product=self.finished,
            quantity_ordered=Decimal('2.0000'),
            unit_price=Decimal('100.00'),
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SalesOrderItem.objects.filter(pk=item.pk).update(quantity_ordered=Decimal('0.0000'))

    def test_purchase_order_item_rejects_non_positive_and_supplier_mismatch_on_save(self):
        po_a = PurchaseOrder.objects.create(supplier=self.supplier_a)
        with self.assertRaises(ValidationError):
            PurchaseOrderItem.objects.create(
                purchase_order=po_a,
                product=self.raw_a,
                quantity_ordered=Decimal('0.00'),
                price_per_unit=Decimal('10.00'),
            )

        po_b = PurchaseOrder.objects.create(supplier=self.supplier_b)
        with self.assertRaises(ValidationError):
            PurchaseOrderItem.objects.create(
                purchase_order=po_b,
                product=self.raw_a,
                quantity_ordered=Decimal('10.00'),
                price_per_unit=Decimal('10.00'),
            )

    def test_purchase_order_item_db_constraint_rejects_non_positive_quantity(self):
        po_a = PurchaseOrder.objects.create(supplier=self.supplier_a)
        item = PurchaseOrderItem.objects.create(
            purchase_order=po_a,
            product=self.raw_a,
            quantity_ordered=Decimal('5.0000'),
            price_per_unit=Decimal('10.00'),
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                PurchaseOrderItem.objects.filter(pk=item.pk).update(quantity_ordered=Decimal('-1.0000'))

    def test_invoice_and_credit_note_line_db_constraints_reject_non_positive_quantity(self):
        inv = SalesInvoice.objects.create(customer=self.customer, status='DRAFT')
        inv_line = SalesInvoiceLine.objects.create(
            invoice=inv,
            product=self.finished,
            quantity=Decimal('2.0000'),
            unit_price=Decimal('50.00'),
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SalesInvoiceLine.objects.filter(pk=inv_line.pk).update(quantity=Decimal('0.0000'))

        cn = CreditNote.objects.create(customer=self.customer, status='DRAFT')
        cn_line = CreditNoteLine.objects.create(
            credit_note=cn,
            product=self.finished,
            quantity=Decimal('1.0000'),
            unit_price=Decimal('50.00'),
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                CreditNoteLine.objects.filter(pk=cn_line.pk).update(quantity=Decimal('0.0000'))


class FIN07InvoiceStateMachineAndImmutabilityTest(TestCase):
    """FIN-07: Invoice transition state machine, immutability, payment guards, and cancellation ledger parity."""

    def setUp(self):
        self.customer = CustomerFactory()
        self.product = FinishedProductFactory(selling_price=Decimal('250.00'))

    def _create_posted_invoice(self, qty=Decimal('4.0000'), unit_price=Decimal('250.00')):
        inv = SalesInvoice.objects.create(
            customer=self.customer,
            invoice_date=timezone.now().date(),
            status='DRAFT',
        )
        line = SalesInvoiceLine.objects.create(
            invoice=inv,
            product=self.product,
            quantity=qty,
            unit_price=unit_price,
        )
        inv.recalculate_totals(save=True)
        inv.transition('POSTED', save=True)
        inv.refresh_from_db()
        return inv, line

    def test_invalid_transitions_rejected_via_transition_and_raw_save(self):
        draft_inv = SalesInvoiceFactory(customer=self.customer, status='DRAFT', subtotal=Decimal('500.00'))
        with self.assertRaises(ValidationError):
            draft_inv.transition('PAID')

        draft_inv.status = 'PAID'
        with self.assertRaises(ValidationError):
            draft_inv.save()

        posted_inv, _ = self._create_posted_invoice()
        with self.assertRaises(ValidationError):
            posted_inv.transition('DRAFT')

        posted_inv.status = 'DRAFT'
        with self.assertRaises(ValidationError):
            posted_inv.save()

    def test_posted_invoice_amount_and_line_mutations_rejected(self):
        inv, line = self._create_posted_invoice()

        # Raw ORM amount edit on POSTED invoice must raise ValidationError
        inv.subtotal = Decimal('999.00')
        with self.assertRaises(ValidationError):
            inv.save()

        inv.refresh_from_db()
        inv.tax_amount = Decimal('160.00')
        with self.assertRaises(ValidationError):
            inv.save()

        # Adding a new line on POSTED invoice must raise ValidationError
        with self.assertRaises(ValidationError):
            SalesInvoiceLine.objects.create(
                invoice=inv,
                product=self.product,
                quantity=Decimal('1.0000'),
                unit_price=Decimal('250.00'),
            )

        # Editing existing line on POSTED invoice must raise ValidationError
        line.quantity = Decimal('5.0000')
        with self.assertRaises(ValidationError):
            line.save()

        # Deleting existing line on POSTED invoice must raise ValidationError
        with self.assertRaises(ValidationError):
            line.delete()

        # Calling recalculate_totals on POSTED invoice must raise ValidationError
        with self.assertRaises(ValidationError):
            inv.recalculate_totals(save=True)

    def test_stale_draft_instance_cannot_bypass_posted_immutability(self):
        draft_inv = SalesInvoiceFactory(customer=self.customer, status='DRAFT', subtotal=Decimal('500.00'))
        # Transition via a separate ORM instance so draft_inv holds stale _orig_status='DRAFT'
        fresh_inv = SalesInvoice.objects.get(pk=draft_inv.pk)
        fresh_inv.transition('POSTED', save=True)

        draft_inv.subtotal = Decimal('999.00')
        with self.assertRaises(ValidationError):
            draft_inv.save()

        with self.assertRaises(ValidationError):
            draft_inv.recalculate_totals(save=True)

    def test_payment_rejected_against_draft_and_cancelled_invoices(self):
        draft_inv = SalesInvoiceFactory(customer=self.customer, status='DRAFT', subtotal=Decimal('300.00'))
        with self.assertRaises(ValidationError):
            SalesInvoicePayments.objects.create(
                invoice=draft_inv,
                amount=Decimal('100.00'),
                payment_method='CASH',
            )

        draft_inv.transition('CANCELLED', save=True)
        with self.assertRaises(ValidationError):
            SalesInvoicePayments.objects.create(
                invoice=draft_inv,
                amount=Decimal('100.00'),
                payment_method='CASH',
            )

    def test_update_payment_status_zero_paid_never_reverts_posted_to_draft(self):
        inv, _ = self._create_posted_invoice()
        self.assertEqual(inv.total_paid, Decimal('0.00'))
        inv.update_payment_status(save=True)
        inv.refresh_from_db()
        self.assertEqual(inv.status, 'POSTED')

    def test_posted_to_cancelled_removes_orphaned_revenue_entry_for_reconciliation_parity(self):
        inv, _ = self._create_posted_invoice(qty=Decimal('4.0000'), unit_price=Decimal('250.00'))
        self.assertEqual(
            FinanceEntry.objects.filter(sales_invoice=inv, entry_type='REVENUE', category='SALES').count(),
            1,
        )

        # Cancel unpaid POSTED invoice
        inv.transition('CANCELLED', save=True)
        inv.refresh_from_db()
        self.assertEqual(inv.status, 'CANCELLED')

        # Orphaned REVENUE/SALES entry must be removed
        self.assertEqual(
            FinanceEntry.objects.filter(sales_invoice=inv, entry_type='REVENUE', category='SALES').count(),
            0,
        )

        # Step 2.4.1 reconciliation invariant must hold
        invoiced = (
            SalesInvoice.objects.exclude(status__in=['DRAFT', 'CANCELLED'])
            .aggregate(t=Sum('total_amount'))['t']
            or Decimal('0.00')
        )
        revenue = (
            FinanceEntry.objects.filter(entry_type='REVENUE', category='SALES')
            .aggregate(t=Sum('amount'))['t']
            or Decimal('0.00')
        )
        self.assertEqual(invoiced, revenue)

    def test_cannot_cancel_paid_or_partially_paid_invoice(self):
        inv, _ = self._create_posted_invoice(qty=Decimal('4.0000'), unit_price=Decimal('250.00'))
        SalesInvoicePayments.objects.create(
            invoice=inv,
            amount=Decimal('400.00'),
            payment_method='CASH',
        )
        inv.refresh_from_db()
        self.assertEqual(inv.status, 'PARTIALLY_PAID')
        with self.assertRaises(ValidationError):
            inv.transition('CANCELLED', save=True)


class PnLPaymentNeutralityAndAVCOPrecisionTest(TestCase):
    """P&L neutrality of RECEIPT entries and 4-decimal AVCO precision (FIN-01, FIN-03)."""

    def test_pnl_revenue_and_expenses_unaffected_by_invoice_payment(self):
        customer = CustomerFactory()
        inv = SalesInvoiceFactory(
            customer=customer,
            status='POSTED',
            subtotal=Decimal('2000.00'),
            tax_amount=Decimal('0.00'),
        )
        before = get_profit_and_loss_summary()

        SalesInvoicePayments.objects.create(
            invoice=inv,
            amount=Decimal('2000.00'),
            payment_method='CASH',
            reference_number='PNL-NEUTRAL-01',
        )
        after = get_profit_and_loss_summary()

        self.assertEqual(before['total_revenue'], Decimal('2000.00'))
        self.assertEqual(after['total_revenue'], Decimal('2000.00'))
        self.assertEqual(before['operating_expenses'], after['operating_expenses'])
        self.assertEqual(
            FinanceEntry.objects.filter(entry_type='RECEIPT', category='ACCOUNTS_RECEIVABLE').count(),
            1,
        )

    def test_avco_preserves_four_decimal_precision(self):
        raw = RawProductFactory()
        inv = stock.receive(
            raw,
            'Main Warehouse',
            Decimal('10.0000'),
            Decimal('10.1234'),
            reference='AVCO-1',
        )
        self.assertEqual(inv.unit_cost, Decimal('10.1234'))

        inv = stock.receive(
            raw,
            'Main Warehouse',
            Decimal('10.0000'),
            Decimal('12.5678'),
            reference='AVCO-2',
        )
        inv.refresh_from_db()
        # (10 * 10.1234 + 10 * 12.5678) / 20 = 11.3456
        self.assertEqual(inv.unit_cost, Decimal('11.3456'))

    def test_finance_entry_category_validation_rules(self):
        with self.assertRaises(ValidationError):
            FinanceEntry.objects.create(
                entry_type='RECEIPT',
                category='SALES',
                amount=Decimal('100.00'),
                entry_date=timezone.now().date(),
            )
        with self.assertRaises(ValidationError):
            FinanceEntry.objects.create(
                entry_type='REVENUE',
                category='ACCOUNTS_RECEIVABLE',
                amount=Decimal('100.00'),
                entry_date=timezone.now().date(),
            )
        with self.assertRaises(ValidationError):
            FinanceEntry.objects.create(
                entry_type='EXPENSE',
                category='CUSTOMER_CREDIT_LIABILITY',
                amount=Decimal('100.00'),
                entry_date=timezone.now().date(),
            )
