"""Tests for the broken-calc demo calculator.

The ``multiply`` test is expected to fail until the autonomous PR pipeline
fixes the deliberate bug in ``src/calculator.py``.
"""

from __future__ import annotations

import pytest

from src.calculator import add, divide, multiply, subtract


@pytest.mark.parametrize(
    "a,b,expected",
    [
        (1, 2, 3),
        (0, 0, 0),
        (-1, 1, 0),
        (2.5, 0.5, 3.0),
    ],
)
def test_add(a: float, b: float, expected: float) -> None:
    assert add(a, b) == expected


@pytest.mark.parametrize(
    "a,b,expected",
    [
        (5, 3, 2),
        (0, 0, 0),
        (-1, -1, 0),
        (2.5, 0.5, 2.0),
    ],
)
def test_subtract(a: float, b: float, expected: float) -> None:
    assert subtract(a, b) == expected


@pytest.mark.parametrize(
    "a,b,expected",
    [
        (2, 3, 6),
        (0, 5, 0),
        (-2, 3, -6),
        (2.5, 4, 10.0),
    ],
)
def test_multiply(a: float, b: float, expected: float) -> None:
    assert multiply(a, b) == expected


@pytest.mark.parametrize(
    "a,b,expected",
    [
        (6, 3, 2),
        (1, 2, 0.5),
        (-6, 3, -2),
        (7.5, 2.5, 3.0),
    ],
)
def test_divide(a: float, b: float, expected: float) -> None:
    assert divide(a, b) == expected


def test_divide_by_zero_raises() -> None:
    with pytest.raises(ZeroDivisionError):
        divide(1, 0)
