"""Теоретическая масса металлопроката.

Размеры — в миллиметрах, плотность — в кг/м³, результат — в килограммах.
"""
import math

DEFAULT_DENSITY = 7850.0  # кг/м³, сталь
_MM3_TO_M3 = 1e-9


def _check_positive(**values):
    for name, value in values.items():
        if not value > 0:
            raise ValueError(f"{name} должен быть больше нуля")


def sheet_weight(thickness, width, length, density=DEFAULT_DENSITY):
    """Масса листа, кг. thickness, width, length — мм; density — кг/м³."""
    _check_positive(thickness=thickness, width=width, length=length, density=density)
    return thickness * width * length * _MM3_TO_M3 * density


def round_tube_weight(outer_diameter, wall_thickness, length, density=DEFAULT_DENSITY):
    """Масса круглой трубы, кг. Размеры — мм; density — кг/м³."""
    _check_positive(outer_diameter=outer_diameter, wall_thickness=wall_thickness,
                    length=length, density=density)
    if wall_thickness >= outer_diameter / 2:
        raise ValueError("стенка должна быть меньше половины наружного диаметра")
    area = math.pi * wall_thickness * (outer_diameter - wall_thickness)
    return area * length * _MM3_TO_M3 * density
