from decimal import ROUND_HALF_UP, Decimal

from django.db.models import DecimalField, F, TextField
from django.db.models.functions import Cast

from pyracast.openmeteo.series import Point


def coordinate_decimal(value: float) -> Decimal:
    rounded = Decimal(repr(value)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return rounded if rounded else rounded.copy_abs()


def coordinate_decimal_sql(coordinate: str | F) -> Cast:
    # Agrees with coordinate_decimal while extra_float_digits stays positive (default 1): float8
    # text is then the shortest round trip like repr, and numeric rounds half away from zero.
    return Cast(Cast(coordinate, TextField()), DecimalField(max_digits=5, decimal_places=2))


def rounded_point(latitude: float, longitude: float) -> Point:
    point = Point(latitude, longitude)
    return Point(
        float(coordinate_decimal(point.latitude)), float(coordinate_decimal(point.longitude))
    )
