"""Теоретическая масса равнополочного уголка без скруглений."""

import math


def _check(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: нужно число (int или float)")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name}: значение должно быть конечным")
    if value <= 0:
        raise ValueError(f"{name}: значение должно быть положительным")


def angle_mass(leg_mm, thickness_mm, length_mm, density_kg_m3=7850.0):
    """Масса уголка в кг. Размеры в мм, плотность в кг/м³."""
    _check("leg_mm", leg_mm)
    _check("thickness_mm", thickness_mm)
    _check("length_mm", length_mm)
    _check("density_kg_m3", density_kg_m3)
    if thickness_mm >= leg_mm:
        raise ValueError("thickness_mm должна быть меньше leg_mm")
    area = 2 * leg_mm * thickness_mm - thickness_mm**2
    return area * length_mm * density_kg_m3 * 1e-9
