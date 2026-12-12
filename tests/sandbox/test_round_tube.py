import math

import pytest

from sandbox.round_tube import round_tube_mass

NAMES = ["outer_diameter_mm", "wall_mm", "length_mm", "density_kg_m3"]
BASE = {"outer_diameter_mm": 60, "wall_mm": 3, "length_mm": 1000, "density_kg_m3": 7850.0}


def call(**over):
    return round_tube_mass(**{**BASE, **over})


def test_default_density():
    assert round_tube_mass(60, 3, 1000) == pytest.approx(4.21712, abs=1e-5)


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


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("bad", [0, -1, -0.5, math.nan, math.inf, -math.inf, "5", True, False,
                                 None, 10**400, 1e-308])
def test_invalid_values(name, bad):
    with pytest.raises(ValueError, match=name):
        call(**{name: bad})


@pytest.mark.parametrize("name,bad", [
    ("outer_diameter_mm", 0.99), ("outer_diameter_mm", 3000.1),
    ("wall_mm", 0.09), ("wall_mm", 200.1),
    ("length_mm", 0.9), ("length_mm", 12000.1),
    ("density_kg_m3", 499), ("density_kg_m3", 25001),
])
def test_out_of_range(name, bad):
    with pytest.raises(ValueError, match=name):
        call(**{name: bad})


@pytest.mark.parametrize("d,t", [(60, 30), (60, 31), (10, 5), (10, 6)])
def test_wall_too_thick(d, t):
    with pytest.raises(ValueError, match="2t < D"):
        round_tube_mass(d, t, 1000)
