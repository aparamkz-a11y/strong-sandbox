"""Расчёт массы равнополочного стального уголка."""


def angle_mass(shelf_mm, thickness_mm, length_mm, density=7850):
    """Теоретическая масса равнополочного уголка без скруглений, кг.

    shelf_mm, thickness_mm, length_mm — размеры в миллиметрах;
    density — плотность в кг/м³ (по умолчанию 7850).
    ValueError при неположительных размерах или толщине >= полки.
    """
    if shelf_mm <= 0 or thickness_mm <= 0 or length_mm <= 0:
        raise ValueError("размеры должны быть положительными")
    if thickness_mm >= shelf_mm:
        raise ValueError("толщина должна быть меньше полки")
    area_mm2 = thickness_mm * (2 * shelf_mm - thickness_mm)
    return area_mm2 * length_mm * density / 1e9
