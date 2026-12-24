from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from django import template

register = template.Library()


@register.filter
def ksh(value):
    """Format numeric value as fixed-point Kenyan Shillings (e.g. 'KSh 1,234.50')."""
    if value is None or value == '':
        return ''
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
        quantized = dec.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        return f'KSh {quantized:,.2f}'
    except (InvalidOperation, ValueError, TypeError):
        return ''
