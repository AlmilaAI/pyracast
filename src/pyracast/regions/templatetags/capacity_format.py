from decimal import Decimal

from django import template
from django.utils.formats import localize

register = template.Library()


@register.filter
def capacity_number(value: float) -> str:
    return str(localize(Decimal(str(value)).normalize()))
