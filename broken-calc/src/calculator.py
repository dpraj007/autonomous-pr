"""Simple calculator module used as a demo target for the autonomous PR system.

The :func:`multiply` function contains a deliberate bug: it delegates to
:func:`subtract` instead of performing multiplication. The autonomous PR
pipeline is expected to detect the failing test, locate the bug, and open a
pull request that restores the correct behavior.
"""

from __future__ import annotations


def add(a: float, b: float) -> float:
    """Return the sum of ``a`` and ``b``."""
    return a + b


def subtract(a: float, b: float) -> float:
    """Return the difference ``a - b``."""
    return a - b


def multiply(a: float, b: float) -> float:
    """Return the product of ``a`` and ``b``.

    NOTE: This implementation is intentionally broken for the autonomous PR
    demo. It calls :func:`subtract` instead of multiplying its arguments.
    """
    return subtract(a, b)


def divide(a: float, b: float) -> float:
    """Return the quotient ``a / b``.

    Raises:
        ZeroDivisionError: If ``b`` is zero.
    """
    if b == 0:
        raise ZeroDivisionError("division by zero")
    return a / b
