"""Теоретическая масса прямоугольной и квадратной профильной трубы без скруглений."""

import math

# Включительные допустимые диапазоны: (имя, минимум, максимум, единица).
_SIDE_RANGE = (1, 1000, "мм")
_WALL_RANGE = (0.1, 200, "мм")
_LENGTH_RANGE = (1, 24000, "мм")
_DENSITY_RANGE = (100, 23000, "кг/м³")


def _check(name, value, limits):
    low, high, unit = limits
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: ожидается int или float, получено {type(value).__name__}")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name}: значение должно быть конечным числом")
    # Сравнение до преобразования во float: большие int не вызывают OverflowError.
    if value <= 0:
        raise ValueError(f"{name}: значение должно быть положительным")
    if value < low or value > high:
        raise ValueError(f"{name}: значение вне диапазона {low}–{high} {unit}")
    return value


def profile_tube_mass(width_mm, height_mm, wall_mm, length_mm, density_kg_m3=7850.0):
    """Масса трубы в кг: (W*H - (W-2t)*(H-2t)) * L * плотность * 1e-9, без округления."""
    w = _check("width_mm", width_mm, _SIDE_RANGE)
    h = _check("height_mm", height_mm, _SIDE_RANGE)
    t = _check("wall_mm", wall_mm, _WALL_RANGE)
    length = _check("length_mm", length_mm, _LENGTH_RANGE)
    rho = _check("density_kg_m3", density_kg_m3, _DENSITY_RANGE)
    if 2 * t >= min(w, h):
        raise ValueError("wall_mm: удвоенная толщина должна быть строго меньше меньшей стороны сечения")
    area = w * h - (w - 2 * t) * (h - 2 * t)
    return area * length * rho * 1e-9
