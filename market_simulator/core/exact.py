"""Operand-sized exact Decimal arithmetic.

Fill accounting must not silently lose quantity to context rounding, and it must not
abort on realistic inputs either (float-derived ``Decimal(0.01)`` has ~55 digits, and a
product of two such values needs ~110). Each operation therefore runs in a context sized
from its operands (coefficient lengths plus exponent span), so the result is exact by
construction. A very large sanity cap guards pathological spans (``1E-999999 +
1E+999999``): beyond it ``ArithmeticError`` is raised, never a rounded value.
"""

from __future__ import annotations

import operator
from collections.abc import Callable, Iterable
from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    Clamped,
    Decimal,
    Inexact,
    Overflow,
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


# Fast-path bookkeeping (observable by tests): how often a whole computation was
# already exact in the ambient context vs. had to be recomputed with sized contexts.
STATS: dict[str, int] = {"fast": 0, "fallback": 0}

_ROUNDING_SIGNALS = (Inexact, Rounded, Overflow, Underflow, Subnormal, Clamped)

type ArithOp = Callable[[Decimal, Decimal], Decimal]


def _capped(op: ArithOp) -> ArithOp:
    def run(a: Decimal, b: Decimal) -> Decimal:
        result = op(a, b)
        if result.is_finite() and len(result.as_tuple().digits) > MAX_EXACT_DIGITS:
            raise ArithmeticError(f"result needs more than {MAX_EXACT_DIGITS} digits")
        return result

    return run


def exact_eval[T](fn: Callable[[ArithOp, ArithOp, ArithOp], T]) -> T:
    """Evaluate ``fn(add, sub, mul)`` exactly, with a fast path for ordinary values.

    First ``fn`` runs once with plain operators in a scratch copy of the ambient
    context (traps for rounding signals off, flags cleared). If no rounding signal was
    raised the result is already exact and is returned. Otherwise ``fn`` is re-run with
    the operand-sized exact operators, so the result is identical to the exact path.
    """
    with localcontext() as ctx:
        ctx.clear_flags()
        for signal in _ROUNDING_SIGNALS:
            ctx.traps[signal] = False
        if ctx.prec > MAX_EXACT_DIGITS:
            # A fast-path result can have up to ``prec`` digits: enforce the same sanity
            # cap as the sized path (below the cap, ``prec`` already bounds the digits).
            result = fn(_capped(operator.add), _capped(operator.sub), _capped(operator.mul))
        else:
            result = fn(operator.add, operator.sub, operator.mul)
        clean = not any(ctx.flags[signal] for signal in _ROUNDING_SIGNALS)
    if clean:
        STATS["fast"] += 1
        return result
    STATS["fallback"] += 1
    return fn(exact_add, exact_sub, exact_mul)
