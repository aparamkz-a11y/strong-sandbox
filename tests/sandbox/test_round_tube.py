import math

import pytest

from sandbox.round_tube import round_tube_mass

NAMES = ["outer_diameter_mm", "wall_mm", "length_mm", "density_kg_m3"]
BASE = {"outer_diameter_mm": 60, "wall_mm": 3, "length_mm": 1000, "density_kg_m3": 7850.0}


def call(**over):
    return round_tube_mass(**{**BASE, **over})


def test_default_density():
    assert round_tube_mass(60, 3, 1000) == pytest.approx(4.21712, abs=5e-6, rel=0)


def test_explicit_density():
    assert round_tube_mass(60, 3, 1000, 1000) == pytest.approx(0.537212, abs=1e-6)


def test_formula_not_rounded():
    expected = math.pi * 3 * 57 * 1000 * 7850 * 1e-9
    assert round_tube_mass(60.0, 3.0, 1000.0) == expected


@pytest.mark.parametrize("name,value", [
    ("outer_diameter_mm", 1000), ("outer_diameter_mm", 3000),
    ("wall_mm", 0.1), ("wall_mm", 200),
    ("length_mm", 1), ("length_mm", 12000),
    ("density_kg_m3", 500), ("density_kg_m3", 25000),
])
def test_range_bounds_accepted(name, value):
    over = {name: value}
    if name == "outer_diameter_mm":
        over["wall_mm"] = 3
    if name == "wall_mm":
        over["outer_diameter_mm"] = 500
    assert call(**over) > 0


def test_diameter_lower_bound():
    assert call(outer_diameter_mm=1, wall_mm=0.1) > 0


# Причина отказа для каждого класса недопустимых значений
REASON_TYPE = "нужно число"
REASON_FINITE = "конечным"
REASON_POSITIVE = "положительным"
REASON_RANGE = "вне диапазона"


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("bad,reason", [
    (0, REASON_POSITIVE), (-1, REASON_POSITIVE), (-0.5, REASON_POSITIVE),
    (math.nan, REASON_FINITE), (math.inf, REASON_FINITE), (-math.inf, REASON_FINITE),
    ("5", REASON_TYPE), (True, REASON_TYPE), (False, REASON_TYPE), (None, REASON_TYPE),
    (10**400, REASON_RANGE), (1e-308, REASON_RANGE),
])
def test_invalid_values(name, bad, reason):
    with pytest.raises(ValueError, match=name) as exc:
        call(**{name: bad})
    assert reason in str(exc.value)


@pytest.mark.parametrize("name,bad", [
    ("outer_diameter_mm", 0.99), ("outer_diameter_mm", 3000.1),
    ("wall_mm", 0.09), ("wall_mm", 200.1),
    ("length_mm", 0.9), ("length_mm", 12000.1),
    ("density_kg_m3", 499), ("density_kg_m3", 25001),
])
def test_out_of_range(name, bad):
    with pytest.raises(ValueError, match=name) as exc:
        call(**{name: bad})
    assert REASON_RANGE in str(exc.value)


@pytest.mark.parametrize("d,t", [(60, 30), (60, 31), (10, 5), (10, 6)])
def test_wall_too_thick(d, t):
    with pytest.raises(ValueError, match="2t < D"):
        round_tube_mass(d, t, 1000)


def test_stage_reference_1_2_and_1_2a():
    # Единый эталон плана этапа: 4,21712 ± 0,00001 кг (формула даёт ~4,217117)
    mass = round_tube_mass(60, 3, 1000, 7850)
    assert mass == pytest.approx(4.21712, abs=1e-5, rel=0)
    assert 4.21708 != pytest.approx(4.21712, abs=1e-5, rel=0)
