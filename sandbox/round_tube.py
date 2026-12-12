"""Теоретическая масса круглой трубы (вымышленные данные, только стандартная библиотека)."""

import math


def _check_positive(name, value):
    # bool является подклассом int, поэтому исключаем его явно
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: нужен int или float, получено {type(value).__name__}")
    # целые числа всегда конечны; isfinite для них не вызываем, чтобы не переводить во float
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name}: значение должно быть конечным")
    if not value > 0:
        raise ValueError(f"{name}: значение должно быть положительным")


def round_tube_mass(outer_diameter_mm, wall_mm, length_mm, density_kg_m3=7850.0):
    """Масса круглой трубы в кг: pi * t * (D - t) * L * rho * 1e-9, без округления."""
    _check_positive("outer_diameter_mm", outer_diameter_mm)
    _check_positive("wall_mm", wall_mm)
    _check_positive("length_mm", length_mm)
    _check_positive("density_kg_m3", density_kg_m3)
    if not 2 * wall_mm < outer_diameter_mm:
        raise ValueError("wall_mm: должно выполняться 2 * wall_mm < outer_diameter_mm")
    return math.pi * wall_mm * (outer_diameter_mm - wall_mm) * length_mm * density_kg_m3 * 1e-9
