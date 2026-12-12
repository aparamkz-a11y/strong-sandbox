import math

import pytest

from sandbox.angle import angle_mass

GOOD = {"leg_mm": 50, "thickness_mm": 5, "length_mm": 1000, "density_kg_m3": 7850.0}
BAD = [0, -1, math.nan, math.inf, -math.inf, "5", None, True, False]


def test_default_density():
    assert angle_mass(50, 5, 1000) == pytest.approx(3.72875)


def test_explicit_density():
    assert angle_mass(50, 5, 1000, 2700.0) == pytest.approx(475 * 1000 * 2700 * 1e-9)


@pytest.mark.parametrize("t", [50, 60, 50.0])
def test_thickness_not_less_than_leg(t):
    with pytest.raises(ValueError):
        angle_mass(50, t, 1000)


@pytest.mark.parametrize("name", list(GOOD))
@pytest.mark.parametrize("bad", BAD, ids=repr)
def test_invalid_argument(name, bad):
    args = dict(GOOD)
    args[name] = bad
    with pytest.raises(ValueError):
        angle_mass(**args)
