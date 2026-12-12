import math
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "sandbox"))

from angle import angle_mass  # noqa: E402

NAMES = ["leg_mm", "thickness_mm", "length_mm", "density_kg_m3"]
BASE = {"leg_mm": 50, "thickness_mm": 5, "length_mm": 1000, "density_kg_m3": 7850.0}
LIMITS = {
    "leg_mm": (10, 300),
    "thickness_mm": (1, 40),
    "length_mm": (1, 12000),
    "density_kg_m3": (1000, 25000),
}


def call(**over):
    args = dict(BASE)
    args.update(over)
    return angle_mass(**args)


def test_reference_mass():
    assert angle_mass(50, 5, 1000) == pytest.approx(3.72875)


def test_explicit_density():
    assert angle_mass(50, 5, 1000, 2700) == pytest.approx(1.2825)
    assert call(density_kg_m3=2700) == pytest.approx(1.2825)


def test_float_inputs():
    assert angle_mass(50.0, 5.0, 1000.0) == pytest.approx(3.72875)


@pytest.mark.parametrize("thickness", [50, 50.0, 60, 100])
def test_thickness_not_less_than_leg(thickness):
    with pytest.raises(ValueError):
        angle_mass(50, thickness, 1000)


def test_thickness_equal_leg_at_range_edge():
    with pytest.raises(ValueError):
        angle_mass(40, 40, 1000)


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    "bad",
    [0, -1, -1.5, math.nan, math.inf, -math.inf, "5", None, [1], True, False,
     10**400, 1e-308],
)
def test_invalid_values(name, bad):
    with pytest.raises(ValueError) as exc:
        call(**{name: bad})
    assert name in str(exc.value)


@pytest.mark.parametrize("name", NAMES)
def test_out_of_range(name):
    low, high = LIMITS[name]
    for bad in (low - 1e-6, high + 1e-6):
        with pytest.raises(ValueError) as exc:
            call(**{name: bad})
        msg = str(exc.value)
        assert name in msg
        assert str(low) in msg and str(high) in msg


def test_thickness_greater_than_leg_both_in_range():
    with pytest.raises(ValueError) as exc:
        angle_mass(30, 35, 1000)
    assert "thickness_mm" in str(exc.value)


@pytest.mark.parametrize("name", NAMES)
def test_range_bounds_accepted(name):
    low, high = LIMITS[name]
    for good in (low, high):
        over = {name: good}
        if name == "leg_mm":
            over["thickness_mm"] = 1
        if name == "thickness_mm":
            over["leg_mm"] = 300
        assert call(**over) > 0
