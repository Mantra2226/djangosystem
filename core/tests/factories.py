from decimal import Decimal
import factory
from django.utils import timezone

from core.models import (
    BillOfMaterial,
    BOMItem,
    Customer,
    Inventory,
    Product,
    SalesInvoice,
    Supplier,
    WorkOrder,
)


class SupplierFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Supplier

    name = factory.Sequence(lambda n: f'Test Supplier {n + 1}')
    contact_info = factory.Sequence(lambda n: f'supplier{n + 1}@erp-test.local')


class ProductFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Product

    name = factory.Sequence(lambda n: f'Test Product {n + 1}')
    product_type = 'FINISHED'
    category = factory.LazyAttribute(
        lambda o: {
            'RAW': 'Raw Materials',
            'INTERMEDIATE': 'Sub-Assemblies',
            'FINISHED': 'Finished Goods',
        }.get(o.product_type, 'General')
    )
    unit_of_measurement = factory.LazyAttribute(
        lambda o: 'kg' if o.product_type in ('RAW', 'INTERMEDIATE') else 'pcs'
    )
    supplier = factory.LazyAttribute(
        lambda o: SupplierFactory() if o.product_type == 'RAW' else None
    )
    selling_price = factory.LazyAttribute(
        lambda o: None if o.product_type == 'RAW' else Decimal('150.00')
    )

    class Params:
        raw = factory.Trait(
            product_type='RAW',
            selling_price=None,
        )
        intermediate = factory.Trait(
            product_type='INTERMEDIATE',
            supplier=None,
            selling_price=Decimal('75.00'),
        )
        finished = factory.Trait(
            product_type='FINISHED',
            supplier=None,
            selling_price=Decimal('150.00'),
        )


class RawProductFactory(ProductFactory):
    name = factory.Sequence(lambda n: f'Raw Material {n + 1}')
    product_type = 'RAW'


class IntermediateProductFactory(ProductFactory):
    name = factory.Sequence(lambda n: f'Intermediate Base {n + 1}')
    product_type = 'INTERMEDIATE'
    selling_price = Decimal('75.00')


class FinishedProductFactory(ProductFactory):
    name = factory.Sequence(lambda n: f'Finished Good {n + 1}')
    product_type = 'FINISHED'
    selling_price = Decimal('150.00')


class InventoryFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Inventory

    product = factory.SubFactory(RawProductFactory)
    location = 'Main Warehouse'
    quantity_available = Decimal('100.00')
    quantity_allocated = Decimal('0.0000')
    unit_cost = Decimal('25.00')

    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        """
        Product.save() auto-creates a zero-quantity Inventory row at 'Main Warehouse'
        for FINISHED products, and Inventory enforces unique_together = ('product', 'location').
        Upsert cleanly and call .save() so valuation and specified quantities are persisted.
        """
        product = kwargs.pop('product')
        location = kwargs.pop('location', 'Main Warehouse')
        inv, _ = model_class.objects.get_or_create(
            product=product,
            location=location,
            defaults=kwargs,
        )
        for field, value in kwargs.items():
            setattr(inv, field, value)
        inv.save()
        return inv


class BillOfMaterialFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = BillOfMaterial

    product = factory.SubFactory(FinishedProductFactory)
    name = factory.LazyAttribute(lambda o: f'BOM - {o.product.name}')
    is_active = True

    @factory.post_generation
    def items(self, create, extracted, **kwargs):
        if not create or not extracted:
            return
        if isinstance(extracted, int):
            for _ in range(extracted):
                BOMItemFactory(bom=self, **kwargs)
        else:
            for item_spec in extracted:
                if isinstance(item_spec, tuple):
                    comp, qty = item_spec
                    BOMItemFactory(bom=self, component=comp, quantity_required=qty)
                elif isinstance(item_spec, dict):
                    BOMItemFactory(bom=self, **item_spec)


BOMFactory = BillOfMaterialFactory


class BOMItemFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = BOMItem

    bom = factory.SubFactory(BillOfMaterialFactory)
    component = factory.SubFactory(RawProductFactory)
    quantity_required = Decimal('1.0000')

    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        obj = model_class(*args, **kwargs)
        obj.full_clean()
        obj.save()
        return obj


class CustomerFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Customer

    customer_name = factory.Sequence(lambda n: f'Test Customer {n + 1}')
    contact_info = factory.Sequence(lambda n: f'customer{n + 1}@client.local')
    shipping_address = factory.Sequence(lambda n: f'{100 + n} Industrial Area, Nairobi')


class WorkOrderFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = WorkOrder

    bill_of_material = None
    product = factory.LazyAttribute(
        lambda o: o.bill_of_material.product if o.bill_of_material else FinishedProductFactory()
    )
    quantity_produced = Decimal('50.00')
    scrap_quantity = Decimal('0.00')
    production_start_date = factory.LazyFunction(lambda: timezone.now().date())
    status = 'DRAFT'


class SalesInvoiceFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = SalesInvoice

    customer = factory.SubFactory(CustomerFactory)
    invoice_date = factory.LazyFunction(lambda: timezone.now().date())
    subtotal = Decimal('1000.00')
    tax_amount = Decimal('0.00')
    total_amount = factory.LazyAttribute(
        lambda o: (o.subtotal + o.tax_amount).quantize(Decimal('0.01'))
    )
    status = 'DRAFT'
