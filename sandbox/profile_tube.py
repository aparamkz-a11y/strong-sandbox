"""Теоретическая масса прямоугольной и квадратной профильной трубы."""

import math


def _check(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: нужен int или float")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name}: значение должно быть конечным")
    if value <= 0:
        raise ValueError(f"{name}: значение должно быть положительным")


def profile_tube_mass(width_mm, height_mm, wall_mm, length_mm, density_kg_m3=7850.0):
    """Масса трубы в кг; размеры в мм, плотность в кг/м³, без скруглений."""
    _check("width_mm", width_mm)
    _check("height_mm", height_mm)
    _check("wall_mm", wall_mm)
    _check("length_mm", length_mm)
    _check("density_kg_m3", density_kg_m3)
    if 2 * wall_mm >= min(width_mm, height_mm):
        raise ValueError("2 * wall_mm должно быть меньше меньшей стороны")
    area = width_mm * height_mm - (width_mm - 2 * wall_mm) * (height_mm - 2 * wall_mm)
    return area * length_mm * density_kg_m3 * 1e-9
