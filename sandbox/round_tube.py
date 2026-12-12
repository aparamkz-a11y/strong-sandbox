"""Теоретическая масса круглой трубы (синтетический учебный модуль)."""

import math

# Допустимые диапазоны (границы включены): имя -> (минимум, максимум)
_LIMITS = {
    "outer_diameter_mm": (1, 3000),
    "wall_mm": (0.1, 200),
    "length_mm": (1, 12000),
    "density_kg_m3": (500, 25000),
}


def _check(name, value):
    # bool является подклассом int, поэтому исключаем его явно
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: нужно число int или float, получено {type(value).__name__}")
    # Сравнение int с float точное и не вызывает OverflowError для огромных int
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name}: значение должно быть конечным")
    if value <= 0:
        raise ValueError(f"{name}: значение должно быть положительным")
    low, high = _LIMITS[name]
    if not (low <= value <= high):
        raise ValueError(f"{name}: значение вне диапазона {low}..{high}")


def round_tube_mass(outer_diameter_mm, wall_mm, length_mm, density_kg_m3=7850.0):
    """Масса трубы в кг: pi * t * (D - t) * L * rho * 1e-9, без округления."""
    args = {
        "outer_diameter_mm": outer_diameter_mm,
        "wall_mm": wall_mm,
        "length_mm": length_mm,
        "density_kg_m3": density_kg_m3,
    }
    for name, value in args.items():
        _check(name, value)
    d, t, n, rho = (float(v) for v in args.values())
    if 2 * t >= d:
        raise ValueError("wall_mm: толщина стенки должна удовлетворять условию 2t < D")
    return math.pi * t * (d - t) * n * rho * 1e-9
