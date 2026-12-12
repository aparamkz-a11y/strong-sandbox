"""Теоретическая масса равнополочного уголка без скруглений."""

_LIMITS = {
    "leg_mm": (10, 300),
    "thickness_mm": (1, 40),
    "length_mm": (1, 12000),
    "density_kg_m3": (1000, 25000),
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


def angle_mass(leg_mm, thickness_mm, length_mm, density_kg_m3=7850.0):
    """Масса уголка в кг: размеры в мм, плотность в кг/м³, без округления."""
    _check("leg_mm", leg_mm)
    _check("thickness_mm", thickness_mm)
    _check("length_mm", length_mm)
    _check("density_kg_m3", density_kg_m3)
    if thickness_mm >= leg_mm:
        raise ValueError(
            "thickness_mm: толщина должна быть строго меньше ширины полки leg_mm"
        )
    area = 2 * leg_mm * thickness_mm - thickness_mm ** 2
    return area * length_mm * density_kg_m3 * 1e-9
