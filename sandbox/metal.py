"""Калькулятор теоретической массы металлопроката.

Размеры в миллиметрах, плотность в кг/м³, результат в килограммах.
"""

import math

DEFAULT_DENSITY = 7850  # кг/м³, сталь
_MM3_IN_M3 = 1e9


def _check_positive(**dims):
    for name, value in dims.items():
        if not value > 0:
            raise ValueError(f"{name} должен быть больше нуля: {value}")


def sheet_weight(thickness, width, length, density=DEFAULT_DENSITY):
    """Масса листа, кг. thickness, width, length — мм; density — кг/м³."""
    _check_positive(thickness=thickness, width=width, length=length,
                    density=density)
    volume_m3 = thickness * width * length / _MM3_IN_M3
    return volume_m3 * density


def pipe_weight(outer_diameter, wall_thickness, length, density=DEFAULT_DENSITY):
    """Масса круглой трубы, кг. Размеры в мм; density — кг/м³.

    Стенка должна быть строго меньше половины наружного диаметра.
    """
    _check_positive(outer_diameter=outer_diameter,
                    wall_thickness=wall_thickness, length=length,
                    density=density)
    if wall_thickness >= outer_diameter / 2:
        raise ValueError("стенка должна быть меньше половины наружного диаметра")
    inner = outer_diameter - 2 * wall_thickness
    area = math.pi * (outer_diameter ** 2 - inner ** 2) / 4
    return area * length / _MM3_IN_M3 * density


def rod_weight(diameter, length, density=DEFAULT_DENSITY):
    """Масса круглого прутка, кг. Размеры в мм; density — кг/м³."""
    _check_positive(diameter=diameter, length=length, density=density)
    area = math.pi * (diameter / 2) ** 2
    return area * length / _MM3_IN_M3 * density


def square_tube_weight(side, wall_thickness, length, density=DEFAULT_DENSITY):
    """Масса квадратной профильной трубы, кг, без учёта скруглений углов.

    Размеры в мм; density — кг/м³. Стенка строго меньше половины стороны.
    """
    _check_positive(side=side, wall_thickness=wall_thickness, length=length,
                    density=density)
    if 2 * wall_thickness >= side:
        raise ValueError("стенка должна быть меньше половины наружной стороны")
    area = side ** 2 - (side - 2 * wall_thickness) ** 2
    return area * length / _MM3_IN_M3 * density
