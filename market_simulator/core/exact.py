"""Operand-sized exact Decimal arithmetic.

Fill accounting must not silently lose quantity to context rounding, and it must not
abort on realistic inputs either (float-derived ``Decimal(0.01)`` has ~55 digits, and a
product of two such values needs ~110). Each operation therefore runs in a context sized
from its operands (coefficient lengths plus exponent span), so the result is exact by
construction. A very large sanity cap guards pathological spans (``1E-999999 +
1E+999999``): beyond it ``ArithmeticError`` is raised, never a rounded value.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    Decimal,
    Inexact,
    Rounded,
    Subnormal,
    Underflow,
    localcontext,
)

MAX_EXACT_DIGITS = 1000  # sanity cap only; realistic operands need far fewer digits


def _run(prec: int, op: Callable[[], Decimal], what: str) -> Decimal:
    prec = max(prec, 1)
    if prec > MAX_EXACT_DIGITS:
        raise ArithmeticError(f"{what} needs {prec} digits (cap {MAX_EXACT_DIGITS})")
    with localcontext() as ctx:
        ctx.prec = prec
        ctx.Emax = MAX_EMAX
        ctx.Emin = MIN_EMIN
        for signal in (Inexact, Rounded, Underflow, Subnormal):
            ctx.traps[signal] = False
        ctx.clear_flags()
        result = op()
        if ctx.flags[Inexact]:
            raise ArithmeticError(f"{what} is not exactly representable")
    return result


def _span_digits(a: Decimal, b: Decimal) -> int:
    exp_a = int(a.as_tuple().exponent)
    exp_b = int(b.as_tuple().exponent)
    return max(a.adjusted(), b.adjusted()) - min(exp_a, exp_b) + 2


def exact_add(a: Decimal, b: Decimal) -> Decimal:
    """``a + b`` without rounding."""
    if not (a.is_finite() and b.is_finite()):
        return a + b
    if b.is_zero():
        return a
    if a.is_zero():
        return b
    return _run(_span_digits(a, b), lambda: a + b, f"{a} + {b}")


def exact_sub(a: Decimal, b: Decimal) -> Decimal:
    """``a - b`` without rounding."""
    if not (a.is_finite() and b.is_finite()):
        return a - b
    if b.is_zero():
        return a
    if a.is_zero():
        return b.copy_negate()
    return _run(_span_digits(a, b), lambda: a - b, f"{a} - {b}")


def exact_mul(a: Decimal, b: Decimal) -> Decimal:
    """``a * b`` without rounding."""
    if not (a.is_finite() and b.is_finite()):
        return a * b
    return _run(len(a.as_tuple().digits) + len(b.as_tuple().digits), lambda: a * b, f"{a} * {b}")


def exact_sum(values: Iterable[Decimal]) -> Decimal:
    """Exact sum of ``values`` (0 for an empty iterable)."""
    total = Decimal("0")
    for value in values:
        total = exact_add(total, value)
    return total
