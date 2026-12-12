"""Теоретическая масса прямоугольной и квадратной профильной трубы без скруглений."""

import math


def _check(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: нужен int или float, не bool")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name}: значение должно быть конечным")
    if value <= 0:
        raise ValueError(f"{name}: значение должно быть положительным")


def profile_tube_mass(width_mm, height_mm, wall_mm, length_mm, density_kg_m3=7850.0):
    """Масса трубы в кг. Размеры в мм, плотность в кг/м³."""
    _check("width_mm", width_mm)
    _check("height_mm", height_mm)
    _check("wall_mm", wall_mm)
    _check("length_mm", length_mm)
    _check("density_kg_m3", density_kg_m3)
    if 2 * wall_mm >= min(width_mm, height_mm):
        raise ValueError("wall_mm: 2 × wall_mm должно быть меньше меньшей стороны")
    # Эквивалент W×H − (W−2t)×(H−2t), без вычитания близких величин
    # Слагаемые умножаются на t по отдельности, чтобы сумма не переполнялась
    area_mm2 = 2 * (wall_mm * (width_mm - wall_mm) + wall_mm * (height_mm - wall_mm))
    # Множители применяются по очереди так, чтобы промежуточное значение
    # не уходило за пределы float, если итог представим
    result = area_mm2
    factors = [length_mm, density_kg_m3, 1e-9]
    while factors:
        big = abs(result) > 1.0
        pick = next((f for f in factors if (f < 1.0) == big), factors[0])
        factors.remove(pick)
        result *= pick
    return result
