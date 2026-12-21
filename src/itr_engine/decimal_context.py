"""Engine-owned Decimal context."""

from decimal import Context, ROUND_HALF_UP, localcontext
from functools import wraps


ENGINE_DECIMAL_CONTEXT = Context(prec=38, rounding=ROUND_HALF_UP)
DECIMAL_CONTEXT_RELEASE = "decimal-38-half-up-v1"


def fixed_decimal_context(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        with localcontext(ENGINE_DECIMAL_CONTEXT):
            return function(*args, **kwargs)

    return wrapper

