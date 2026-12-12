"""Теоретическая масса прямоугольного листа."""

_LIMITS = {
    "length_mm": (1, 12000),
    "width_mm": (1, 4000),
    "thickness_mm": (0.1, 200),
    "density_kg_m3": (1000, 23000),
}


def _check(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: допустимы только int и float, не bool")
    low, high = _LIMITS[name]
    # Сравнение int с float точное, преобразование не нужно; NaN не проходит.
    if not (low <= value <= high):
        raise ValueError(
            f"{name}: значение должно быть конечным и лежать в диапазоне "
            f"от {low} до {high} включительно"
        )


def sheet_mass(length_mm, width_mm, thickness_mm, density_kg_m3=7850.0):
    """Масса листа в кг: размеры в мм, плотность в кг/м³, без округления."""
    _check("length_mm", length_mm)
    _check("width_mm", width_mm)
    _check("thickness_mm", thickness_mm)
    _check("density_kg_m3", density_kg_m3)
    return length_mm * width_mm * thickness_mm * density_kg_m3 * 1e-9
