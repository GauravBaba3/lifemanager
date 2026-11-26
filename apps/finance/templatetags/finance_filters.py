from decimal import Decimal, InvalidOperation

from django import template

from ..utils import format_inr

register = template.Library()


@register.filter(name='inr')
def inr_filter(value):
    return format_inr(value, include_symbol=True)


@register.filter(name='inr_signed')
def inr_signed_filter(value):
    try:
        dec = Decimal(str(value or 0))
    except (InvalidOperation, ValueError, TypeError):
        dec = Decimal('0.00')
    formatted = format_inr(dec, include_symbol=True)
    if dec > 0:
        return f"+{formatted}"
    return formatted
