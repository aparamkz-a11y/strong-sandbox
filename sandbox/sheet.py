"""Теоретическая масса листа."""

import math
from fractions import Fraction


def _check(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: допустимы только int и float")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name}: значение должно быть конечным")
    if value <= 0:
        raise ValueError(f"{name}: значение должно быть положительным")


def sheet_mass(length_mm, width_mm, thickness_mm, density_kg_m3=7850.0):
    """Масса листа в кг; размеры в мм, плотность в кг/м³."""
    _check("length_mm", length_mm)
    _check("width_mm", width_mm)
    _check("thickness_mm", thickness_mm)
    _check("density_kg_m3", density_kg_m3)
    # Точная дробная арифметика: большие int не приводятся к float заранее.
    product = (
        Fraction(length_mm)
        * Fraction(width_mm)
        * Fraction(thickness_mm)
        * Fraction(density_kg_m3)
    )
    return float(product / 10**9)
